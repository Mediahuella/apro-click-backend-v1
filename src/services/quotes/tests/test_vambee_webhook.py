"""Tests del webhook de Vambee IA (``POST /api/v1/quotes/webhooks/vambee``).

Crear y editar cotizaciones desde el chat de Vambee con el id del cliente
logueado; idempotencia por ``external_id``; firma de sesión; origen en el
Draft Order. Ver ``docs/Webhook Vambee IA.md``.

Ejecutar con:
  cd backend-v1 && python3 -m pytest src/services/quotes/tests/test_vambee_webhook.py -v
"""
from __future__ import annotations

import sys
import uuid as uuid_mod
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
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
from database.models.client import Client  # noqa: E402
from database.models.company import Company  # noqa: E402
from database.models.quote_request import QuoteRequest, QuoteRequestLine  # noqa: E402

from services import draft_order_service, quote_service, vambee_service  # noqa: E402
from services.vambee_service import VambeeError, build_patch_body  # noqa: E402
from utils import vambee_auth  # noqa: E402

CUSTOMER = "7001"
COMPANY_SHOPIFY = "3538649272"
SHOP = "aproclick.myshopify.com"
CATALOGO = {
    "SKU-1": {"id": "gid://shopify/ProductVariant/1", "sku": "SKU-1", "displayName": "Producto 1",
              "stock": {"value": "50"}},
    "SKU-2": {"id": "gid://shopify/ProductVariant/2", "sku": "SKU-2", "displayName": "Producto 2"},
    "SKU-3": {"id": "gid://shopify/ProductVariant/3", "sku": "SKU-3", "displayName": "Producto 3"},
}

PRECIOS = {"SKU-1": "1000.0", "SKU-2": "2000.0", "SKU-3": "3000.0"}


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def entorno(monkeypatch):
    monkeypatch.delenv("VAMBEE_SESSION_SECRET", raising=False)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(vambee_service, "get_session", _get_session)
    monkeypatch.setattr(vambee_service, "resolve_store_token", lambda *a, **k: (SHOP, "tok"))
    monkeypatch.setattr(
        draft_order_service, "graphql_call",
        lambda shop, token, query, variables, **kw: {"productVariants": {"nodes": [
            {**v, "product": {"status": "ACTIVE", "publishedInContext": True},
             "contextualPricing": {"price": {"amount": PRECIOS[sku], "currencyCode": "CLP"}}}
            for sku, v in CATALOGO.items()
        ]}},
    )
    monkeypatch.setattr(
        draft_order_service, "first_location_for_company", lambda *a: "gid://shopify/CompanyLocation/1"
    )
    monkeypatch.setattr(quote_service, "_admin_emails", lambda session, company: [])
    procesadas: list[str] = []
    monkeypatch.setattr(
        quote_service, "procesar_nueva_cotizacion",
        lambda quote_id, **kw: procesadas.append(quote_id) or "COTIZADA",
    )
    patches: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        quote_service, "update_quote_lines",
        lambda quote_id, body: patches.append((quote_id, body)) or {},
    )

    def _get_quote(quote_id, **kw):
        with _get_session() as s:
            q = s.get(QuoteRequest, uuid_mod.UUID(quote_id))
            return q.to_dict() if q else None

    monkeypatch.setattr(quote_service, "get_quote", _get_quote)

    with _get_session() as s:
        empresa = Company(id=uuid_mod.uuid4(), name="Seba SPA", shopify_company_id=COMPANY_SHOPIFY)
        s.add(empresa)
        s.flush()
        s.add(Client(
            company_id=empresa.id, shopify_customer_id=f"gid://shopify/Customer/{CUSTOMER}",
            email="compras@seba.cl", name="Juan Compras",
        ))
        s.commit()
        empresa_id = empresa.id

    return {
        "session": _get_session,
        "procesadas": procesadas,
        "patches": patches,
        "empresa_id": empresa_id,
    }


def _crear(**extra):
    body = {
        "event": "quote.created",
        "external_id": "vmb-1",
        "customer_id": CUSTOMER,
        "lines": [{"sku": "SKU-1", "quantity": 10}, {"sku": "NO-EXISTE", "quantity": 1}],
        "shipping": {"title": "Despacho Rancagua", "price": 15000},
        "comment": "Por WhatsApp",
    }
    body.update(extra)
    return vambee_service.handle_vambee_webhook(body)


# ---------------------------------------------------------------------------
# Creación
# ---------------------------------------------------------------------------
def test_crea_cotizacion_con_origen_y_contacto_del_cliente(entorno):
    status, data = _crear()
    assert status == 201
    assert data["external_id"] == "vmb-1"
    assert data["rejected_lines"] == [{"sku": "NO-EXISTE", "reason": "SKU no encontrado en el catálogo"}]
    assert entorno["procesadas"] == [data["id"]]
    with entorno["session"]() as s:
        q = s.scalar(select(QuoteRequest))
        assert q.source == "VAMBEE_IA"
        assert q.external_id == "vmb-1"
        assert q.company_id == entorno["empresa_id"]
        assert q.shopify_company_id == COMPANY_SHOPIFY
        assert q.requested_by_email == "compras@seba.cl"
        assert q.requested_by_name == "Juan Compras"
        assert q.requested_by_customer_id == CUSTOMER
        assert q.shipping_line == {"title": "Despacho Rancagua", "price": "15000"}
        assert [(ln.sku, ln.quantity, ln.on_demand) for ln in q.lines] == [("SKU-1", 10, False)]
        # Vambee no fija precios: entra a precio de catálogo.
        assert q.lines[0].negotiated_unit_price is None


def test_created_repetido_no_duplica(entorno):
    _, primera = _crear()
    status, segunda = _crear()
    assert status == 200
    assert segunda["id"] == primera["id"]
    assert len(entorno["procesadas"]) == 1


def test_acepta_customer_gid_y_agrupa_skus(entorno):
    status, _ = _crear(
        customer_id=f"gid://shopify/Customer/{CUSTOMER}",
        lines=[{"sku": "sku-1", "quantity": 2}, {"sku": "SKU-1", "quantity": 3}],
    )
    assert status == 201
    with entorno["session"]() as s:
        assert [ln.quantity for ln in s.scalar(select(QuoteRequest)).lines] == [5]


def test_cliente_sin_empresa_403(entorno):
    with pytest.raises(VambeeError) as e:
        _crear(customer_id="9999")
    assert e.value.status == 403


def test_empresa_de_otra_sesion_403(entorno):
    with pytest.raises(VambeeError) as e:
        _crear(shopify_company_id="1111")
    assert e.value.status == 403


def test_cliente_de_varias_empresas_pide_empresa(entorno):
    with entorno["session"]() as s:
        otra = Company(id=uuid_mod.uuid4(), name="Otra", shopify_company_id="2222")
        s.add(otra)
        s.flush()
        s.add(Client(company_id=otra.id, shopify_customer_id=CUSTOMER))
        s.commit()
    with pytest.raises(VambeeError) as e:
        _crear()
    assert e.value.status == 422
    status, _ = _crear(shopify_company_id="2222")
    assert status == 201


def test_sin_skus_validos_422(entorno):
    with pytest.raises(VambeeError) as e:
        _crear(lines=[{"sku": "NO-EXISTE", "quantity": 1}])
    assert e.value.status == 422
    assert e.value.data["rejected_lines"][0]["sku"] == "NO-EXISTE"


@pytest.mark.parametrize("cambio", [
    {"event": "quote.deleted"},
    {"external_id": ""},
    {"customer_id": "abc"},
    {"lines": "SKU-1"},
    {"lines": [{"sku": "SKU-1", "quantity": "diez"}]},
    {"shipping": {"title": "x", "price": "gratis"}},
])
def test_payload_invalido_400(entorno, cambio):
    with pytest.raises(VambeeError) as e:
        _crear(**cambio)
    assert e.value.status == 400


# ---------------------------------------------------------------------------
# Firma de sesión
# ---------------------------------------------------------------------------
def test_con_secreto_exige_firma(entorno, monkeypatch):
    monkeypatch.setenv("VAMBEE_SESSION_SECRET", "s3cr3t")
    with pytest.raises(PermissionError):
        _crear()
    ts = int(__import__("time").time())
    sig = vambee_auth.sign_vambee_session(CUSTOMER, COMPANY_SHOPIFY, ts)
    with pytest.raises(PermissionError):
        _crear(shopify_company_id=COMPANY_SHOPIFY, session_ts=ts, session_sig="0" * 64)
    status, _ = _crear(shopify_company_id=COMPANY_SHOPIFY, session_ts=ts, session_sig=sig)
    assert status == 201


def test_firma_vencida(monkeypatch):
    monkeypatch.setenv("VAMBEE_SESSION_SECRET", "s3cr3t")
    sig = vambee_auth.sign_vambee_session("1", "2", 1000)
    with pytest.raises(PermissionError):
        vambee_auth.verify_vambee_session("1", "2", 1000, sig, now=1000 + 2 * 86400)
    vambee_auth.verify_vambee_session("1", "2", 1000, sig, now=1000 + 60)


def test_firma_coincide_con_liquid(monkeypatch):
    """Liquid ``{{ "7001:3538649272:1765300000" | hmac_sha256: "s3cr3t" }}``: HMAC-SHA256 hex."""
    import hashlib
    import hmac
    monkeypatch.setenv("VAMBEE_SESSION_SECRET", "s3cr3t")
    esperado = hmac.new(b"s3cr3t", b"7001:3538649272:1765300000", hashlib.sha256).hexdigest()
    assert vambee_auth.sign_vambee_session("7001", "3538649272", 1765300000) == esperado


def test_api_key_falla_cerrada(monkeypatch):
    monkeypatch.delenv("VAMBEE_WEBHOOK_API_KEY", raising=False)
    with pytest.raises(PermissionError):
        vambee_auth.require_vambee_webhook_key({"x-api-key": "x"})
    monkeypatch.setenv("VAMBEE_WEBHOOK_API_KEY", "clave")
    with pytest.raises(PermissionError):
        vambee_auth.require_vambee_webhook_key({"x-api-key": "otra"})
    vambee_auth.require_vambee_webhook_key({"X-Api-Key": "clave"})


# ---------------------------------------------------------------------------
# Edición (estado completo → body del PATCH del panel)
# ---------------------------------------------------------------------------
def _quote_con_lineas(**kw) -> QuoteRequest:
    q = QuoteRequest(
        id=uuid_mod.uuid4(), shop_domain=SHOP, status="COTIZADA", source="VAMBEE_IA",
        external_id="vmb-1", shipping_line={"title": "Despacho", "price": "1000"},
        comment="hola", **kw,
    )
    q.lines = [
        QuoteRequestLine(id=uuid_mod.uuid4(), line_number=1, variant_gid="v1", sku="SKU-1", quantity=10),
        QuoteRequestLine(id=uuid_mod.uuid4(), line_number=2, variant_gid="v2", sku="SKU-2", quantity=1,
                         comment="nota"),
    ]
    return q


def test_patch_body_diferencias():
    q = _quote_con_lineas()
    l1, l2 = q.lines
    lineas = [{"sku": "SKU-1", "quantity": 12}, {"sku": "SKU-3", "quantity": 4, "comment": "urgente"}]
    body = {"shipping": None, "comment": "hola"}
    patch = build_patch_body(q, lineas, {"sku-3": Decimal("3000")}, body)
    assert patch == {
        "lines": [{"id": str(l1.id), "quantity": 12}, {"id": str(l2.id), "quantity": 0}],
        "new_lines": [{"sku": "SKU-3", "quantity": 4, "comment": "urgente",
                       "requested_unit_price": Decimal("3000")}],
        "shipping_line": None,
    }


def test_patch_body_sin_cambios_vacio():
    q = _quote_con_lineas()
    lineas = [{"sku": "sku-1", "quantity": 10}, {"sku": "SKU-2", "quantity": 1, "comment": "nota"}]
    body = {"shipping": {"title": "Despacho", "price": 1000}}
    assert build_patch_body(q, lineas, {}, body) == {}


def test_creada_guarda_el_precio_de_lista(entorno):
    """Sin precio, APRO IA rechaza la cotización («Producto con precio inválido»)."""
    _, creada = _crear()
    with entorno["session"]() as s:
        lineas = s.scalars(select(QuoteRequestLine)).all()
        assert {ln.sku: ln.requested_unit_price for ln in lineas} == {
            ln["sku"]: Decimal(PRECIOS[ln["sku"]]) for ln in creada["lines"]
        }
        assert all(ln.negotiated_unit_price is None for ln in lineas)


def test_updated_aplica_patch(entorno):
    _, creada = _crear()
    status, _ = vambee_service.handle_vambee_webhook({
        "event": "quote.updated", "external_id": "vmb-1", "customer_id": CUSTOMER,
        "lines": [{"sku": "SKU-1", "quantity": 20}, {"sku": "SKU-2", "quantity": 1}],
    })
    assert status == 200
    quote_id, body = entorno["patches"][0]
    assert quote_id == creada["id"]
    assert body["lines"][0]["quantity"] == 20
    assert body["new_lines"] == [
        {"sku": "SKU-2", "quantity": 1, "requested_unit_price": Decimal("2000.0")}
    ]
    assert "shipping_line" not in body  # shipping ausente = sin cambios


def test_updated_sin_cotizacion_404(entorno):
    with pytest.raises(VambeeError) as e:
        vambee_service.handle_vambee_webhook({
            "event": "quote.updated", "external_id": "nada", "customer_id": CUSTOMER,
            "lines": [{"sku": "SKU-1", "quantity": 1}],
        })
    assert e.value.status == 404


def test_updated_cerrada_409(entorno):
    _crear()
    with entorno["session"]() as s:
        s.scalar(select(QuoteRequest)).status = "ANULADA"
        s.commit()
    with pytest.raises(VambeeError) as e:
        vambee_service.handle_vambee_webhook({
            "event": "quote.updated", "external_id": "vmb-1", "customer_id": CUSTOMER,
            "lines": [{"sku": "SKU-1", "quantity": 1}],
        })
    assert e.value.status == 409


def test_updated_otro_cliente_403(entorno):
    _crear()
    with entorno["session"]() as s:
        otra = Company(id=uuid_mod.uuid4(), name="Otra", shopify_company_id="2222")
        s.add(otra)
        s.flush()
        s.add(Client(company_id=otra.id, shopify_customer_id="8888"))
        s.commit()
    with pytest.raises(VambeeError) as e:
        vambee_service.handle_vambee_webhook({
            "event": "quote.updated", "external_id": "vmb-1", "customer_id": "8888",
            "lines": [{"sku": "SKU-1", "quantity": 1}],
        })
    assert e.value.status == 403


def test_updated_rechazo_de_shopify_409(entorno, monkeypatch):
    _crear()

    def _falla(quote_id, body):
        raise ValueError("El pedido #1234 ya no se puede editar")

    monkeypatch.setattr(quote_service, "update_quote_lines", _falla)
    with pytest.raises(VambeeError) as e:
        vambee_service.handle_vambee_webhook({
            "event": "quote.updated", "external_id": "vmb-1", "customer_id": CUSTOMER,
            "lines": [{"sku": "SKU-1", "quantity": 3}],
        })
    assert e.value.status == 409


# ---------------------------------------------------------------------------
# Origen en el Draft Order
# ---------------------------------------------------------------------------
def test_draft_de_vambee_lleva_etiqueta_y_atributo():
    q = _quote_con_lineas(shopify_company_id=COMPANY_SHOPIFY)
    entrada = draft_order_service._build_draft_input(q, "gid://shopify/CompanyLocation/1", "gid://c")
    assert entrada["tags"] == ["vambee-ia"]
    assert entrada["customAttributes"] == [{"key": "Origen", "value": "Vambee IA"}]


def test_draft_del_carrito_sin_etiqueta():
    q = _quote_con_lineas(shopify_company_id=COMPANY_SHOPIFY)
    q.source = "CARRITO"
    entrada = draft_order_service._build_draft_input(q, "gid://shopify/CompanyLocation/1", "gid://c")
    assert "tags" not in entrada
    assert "customAttributes" not in entrada


def test_atributos_de_facturacion_conservan_el_origen(monkeypatch):
    """``customAttributes`` reemplaza la lista del draft: el ``Origen`` no se pierde."""
    enviados: dict = {}

    def _graphql(shop, token, query, variables, **kw):
        enviados.update(variables)
        return {"draftOrderUpdate": {"userErrors": []}}

    monkeypatch.setattr(draft_order_service, "graphql_call", _graphql)
    monkeypatch.setattr(
        draft_order_service, "atributos_pedido",
        lambda session, company: [{"key": "Rut", "value": "1-9"}],
    )
    q = _quote_con_lineas(shopify_company_id=COMPANY_SHOPIFY, draft_order_gid="gid://shopify/DraftOrder/1")
    draft_order_service._poner_atributos_facturacion(None, SHOP, "tok", q)
    assert enviados["input"]["customAttributes"] == [
        {"key": "Rut", "value": "1-9"}, {"key": "Origen", "value": "Vambee IA"},
    ]


# ---------------------------------------------------------------------------
# Consulta de precios
# ---------------------------------------------------------------------------
def _nodo(sku, precio, stock="5", **product):
    return {
        "id": "gid://shopify/ProductVariant/1", "sku": sku, "displayName": sku,
        "product": {"status": "ACTIVE", "publishedInContext": True, **product},
        "contextualPricing": {"price": {"amount": precio, "currencyCode": "CLP"}},
        "stock": {"value": stock},
    }


@pytest.fixture()
def shopify_precios(monkeypatch):
    llamadas: list[dict] = []

    def _graphql(shop, token, query, variables, **kw):
        llamadas.append(variables)
        return {"productVariants": {"nodes": [
            _nodo("SKU-1", "14391.0"),
            _nodo("SKU-2", "765.0", stock="0"),
            _nodo("SKU-3", "100.0", publishedInContext=False),
            _nodo("SKU-10", "1.0"),
        ]}}

    monkeypatch.setattr(draft_order_service, "graphql_call", _graphql)
    monkeypatch.setattr(
        draft_order_service, "first_location_for_company",
        lambda shop, token, company: f"loc-{company}",
    )
    return llamadas


def test_precios_de_la_lista_del_cliente(entorno, shopify_precios):
    status, data = vambee_service.consultar_precios(
        {"customer_id": CUSTOMER, "skus": ["sku-1", "SKU-1", "SKU-2", "SKU-3", "NADA"]}
    )
    assert status == 200 and data["tax_included"] is False
    assert [(p["sku"], p["net_price"], p["stock"], p["on_demand"]) for p in data["prices"]] == [
        ("SKU-1", "14391", 5, False), ("SKU-2", "765", 0, True),
    ]
    # No publicado en su catálogo = no disponible para la empresa.
    assert data["not_found"] == ["SKU-3", "NADA"]
    assert shopify_precios[0]["context"] == {"companyLocationId": f"loc-{COMPANY_SHOPIFY}"}


def test_precios_escapa_el_sku(entorno, shopify_precios):
    vambee_service.consultar_precios({"customer_id": CUSTOMER, "skus": ['A" OR sku:*']})
    assert shopify_precios[0]["query"] == 'sku:"A\\" OR sku:*"'


@pytest.mark.parametrize("body, status", [
    ({"customer_id": CUSTOMER}, 400),
    ({"customer_id": CUSTOMER, "skus": [""]}, 400),
    ({"customer_id": CUSTOMER, "skus": [f"S{i}" for i in range(51)]}, 400),
    ({"skus": ["SKU-1"]}, 400),
    ({"customer_id": "999", "skus": ["SKU-1"]}, 403),
    ({"customer_id": CUSTOMER, "shopify_company_id": "1", "skus": ["SKU-1"]}, 403),
])
def test_precios_rechazados(entorno, shopify_precios, body, status):
    with pytest.raises(VambeeError) as e:
        vambee_service.consultar_precios(body)
    assert e.value.status == status
    assert shopify_precios == []


def test_precios_con_firma_activa_la_exige(entorno, shopify_precios, monkeypatch):
    monkeypatch.setenv("VAMBEE_SESSION_SECRET", "s3cr3t")
    with pytest.raises(PermissionError):
        vambee_service.consultar_precios({"customer_id": CUSTOMER, "skus": ["SKU-1"]})
