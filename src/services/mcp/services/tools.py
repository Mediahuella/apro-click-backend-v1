"""Herramientas de lectura del conector MCP de Apro Click (las de productos y
colecciones, con permisos por usuario, están en ``tools_productos.py``).

Dos fuentes:
  - PostgreSQL de Apro Click vía ``MCP_DATABASE_URL``, que apunta al rol
    ``aproclick_mcp_ro`` (solo ``SELECT``; sin acceso a ``shopify_app_installations``).
    Además cada conexión abre en ``READ ONLY`` con ``statement_timeout`` y
    ``consultar_sql`` rechaza todo lo que no sea una única consulta de lectura.
  - Admin API de Shopify (``SHOPIFY_SHOP`` + ``MCP_SHOPIFY_ADMIN_TOKEN`` o, en su
    defecto, ``SHOPIFY_ADMIN_TOKEN``): solo queries; ``mutation``/``subscription``
    se rechazan antes de enviarse.

El stage ``dev`` atiende la tienda y la BD de producción.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import psycopg2
import psycopg2.extras

MAX_FILAS = 500
TIMEOUT_SQL_MS = 15_000


class ConsultaRechazada(ValueError):
    """La consulta no es de solo lectura."""


# --------------------------------------------------------------------------- #
# Base de datos
# --------------------------------------------------------------------------- #
def _dsn() -> str:
    dsn = os.environ.get("MCP_DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("Falta MCP_DATABASE_URL (rol de solo lectura aproclick_mcp_ro)")
    return dsn


@contextmanager
def cursor() -> Iterator[psycopg2.extras.RealDictCursor]:
    conn = psycopg2.connect(
        _dsn(),
        connect_timeout=10,
        application_name="aproclick-mcp",
        options=f"-c default_transaction_read_only=on -c statement_timeout={TIMEOUT_SQL_MS}",
    )
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
        conn.rollback()
    finally:
        conn.close()


def filas(sql: str, params: dict[str, Any] | None = None, limite: int = MAX_FILAS) -> list[dict]:
    with cursor() as cur:
        cur.execute(sql, params or None)
        if cur.description is None:
            return []
        return [dict(f) for f in cur.fetchmany(limite)]


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str, indent=1)


def _rut_normalizado(valor: str) -> str:
    return re.sub(r"[^0-9kK]", "", valor).upper()


def _limite(n: int) -> int:
    return max(1, min(int(n), MAX_FILAS))


_RE_SQL_STRINGS = re.compile(r"'(?:''|[^'])*'|\$(\w*)\$[\s\S]*?\$\1\$|\"(?:\"\"|[^\"])*\"")
_RE_SQL_COMENTARIOS = re.compile(r"--[^\n]*|/\*[\s\S]*?\*/")
_SQL_INICIOS = {"select", "with", "explain", "values", "table", "show"}
_SQL_PROHIBIDAS = re.compile(
    r"\b(insert|update|delete|merge|truncate|drop|alter|create|grant|revoke|copy|call|do|"
    r"commit|rollback|begin|start|savepoint|release|vacuum|analyze|refresh|listen|notify|"
    r"prepare|execute|deallocate|set|reset|lock|cluster|reindex|security|into)\b",
    re.IGNORECASE,
)


def validar_sql_lectura(sql: str) -> str:
    """Acepta solo UNA consulta de lectura. Es una defensa adicional: la barrera
    real es el rol de PostgreSQL sin privilegios de escritura."""
    limpio = _RE_SQL_COMENTARIOS.sub(" ", _RE_SQL_STRINGS.sub("''", sql)).strip()
    limpio = limpio.rstrip().rstrip(";").strip()
    if not limpio:
        raise ConsultaRechazada("La consulta está vacía.")
    if ";" in limpio:
        raise ConsultaRechazada("Solo se permite una sentencia por llamada.")
    primera = limpio.split(None, 1)[0].lower()
    if primera not in _SQL_INICIOS:
        raise ConsultaRechazada("Solo se permiten consultas de lectura (SELECT, WITH, EXPLAIN, …).")
    prohibida = _SQL_PROHIBIDAS.search(limpio)
    if prohibida:
        raise ConsultaRechazada(f"Palabra no permitida en una consulta de solo lectura: {prohibida.group(0).upper()}.")
    return sql.strip().rstrip(";")


def esquema_bd(tabla: str | None = None) -> str:
    """Lista las tablas de la BD de Apro Click o, si se indica `tabla`, sus columnas
    (nombre, tipo, nullable). Úsala antes de escribir SQL con consultar_sql."""
    if not tabla:
        return _json(filas(
            """SELECT c.relname AS tabla, c.reltuples::bigint AS filas_aprox
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind = 'r'
                  AND has_table_privilege(c.oid, 'SELECT')
                ORDER BY c.relname"""
        ))
    return _json(filas(
        """SELECT column_name, data_type, is_nullable, column_default
             FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %(t)s
            ORDER BY ordinal_position""",
        {"t": tabla},
    ))


def consultar_sql(sql: str, limite: int = 200) -> str:
    """Ejecuta UNA consulta SQL de SOLO LECTURA (PostgreSQL) sobre la BD de Apro Click.
    Solo SELECT/WITH/EXPLAIN; escrituras, varias sentencias y SET se rechazan.
    Timeout 15 s; devuelve como máximo `limite` filas (tope 500). Tablas principales:
    companies, clients, company_addresses, user_companies, users, quote_requests,
    quote_request_lines, shopify_orders, company_registration_requests, audit_logs."""
    consulta = validar_sql_lectura(sql)
    n = _limite(limite)
    with cursor() as cur:
        cur.execute(consulta)
        if cur.description is None:
            return "La sentencia no devolvió filas."
        resultado = [dict(f) for f in cur.fetchmany(n + 1)]
    return _json({
        "filas": resultado[:n],
        "total_devuelto": min(len(resultado), n),
        "truncado": len(resultado) > n,
    })


def buscar_empresas(q: str, limite: int = 20) -> str:
    """Busca empresas por nombre, razón social, RUT (con o sin puntos/guion) o
    shopify_company_id. Devuelve lista de precios, forma de pago, vendedores
    asignados y contadores de cotizaciones/pedidos."""
    termino = q.strip()
    return _json(filas(
        """SELECT c.id, c.name, c.billing_razon_social, c.billing_rut, c.company_type,
                  c.payment_type, c.shopify_company_id, c.created_at,
                  (SELECT string_agg(u.given_name || ' ' || u.family_name, ', ')
                     FROM user_companies uc JOIN users u ON u.id = uc.user_id
                    WHERE uc.company_id = c.id) AS vendedores,
                  (SELECT count(*) FROM quote_requests q WHERE q.company_id = c.id) AS cotizaciones,
                  (SELECT count(*) FROM shopify_orders o WHERE o.company_id = c.id) AS pedidos
             FROM companies c
            WHERE c.name ILIKE %(like)s
               OR c.billing_razon_social ILIKE %(like)s
               OR c.shopify_company_id = %(t)s
               OR (%(rut)s <> '' AND upper(regexp_replace(coalesce(c.billing_rut, ''), '[^0-9kK]', '', 'g')) = %(rut)s)
            ORDER BY c.name
            LIMIT %(n)s""",
        {"like": f"%{termino}%", "t": termino, "rut": _rut_normalizado(termino), "n": _limite(limite)},
    ))


def ver_empresa(id_rut_o_shopify_id: str) -> str:
    """Ficha completa de una empresa (por UUID, RUT o shopify_company_id): datos de
    facturación, contactos, sucursales, vendedores, últimas cotizaciones y pedidos."""
    t = id_rut_o_shopify_id.strip()
    empresas = filas(
        """SELECT * FROM companies
            WHERE id::text = %(t)s OR shopify_company_id = %(t)s
               OR upper(regexp_replace(coalesce(billing_rut, ''), '[^0-9kK]', '', 'g')) = %(rut)s
            LIMIT 5""",
        {"t": t, "rut": _rut_normalizado(t) or "-"},
    )
    if not empresas:
        return "Empresa no encontrada."
    resultado = []
    for emp in empresas:
        p = {"id": emp["id"]}
        referido = emp.get("referred_by_user_id")
        resultado.append({
            "empresa": emp,
            "contactos": filas(
                """SELECT id, name, email, phone, is_main_contact, shopify_customer_id
                     FROM clients WHERE company_id = %(id)s ORDER BY is_main_contact DESC, name""", p),
            "sucursales": filas(
                "SELECT * FROM company_addresses WHERE company_id = %(id)s ORDER BY is_primary DESC, label", p),
            "vendedores": filas(
                """SELECT u.id, u.given_name, u.family_name, u.email, u.role, u.codigo_sap
                     FROM user_companies uc JOIN users u ON u.id = uc.user_id
                    WHERE uc.company_id = %(id)s""", p),
            "referido_por": filas(
                "SELECT id, given_name, family_name, email FROM users WHERE id = %(r)s", {"r": referido}
            ) if referido else None,
            "ultimas_cotizaciones": filas(
                """SELECT id, folio, apro_ia_folio, status, apro_ia_status, payment_method,
                          transfer_status, created_at
                     FROM quote_requests WHERE company_id = %(id)s
                    ORDER BY created_at DESC LIMIT 10""", p),
            "ultimos_pedidos": filas(
                """SELECT order_name, financial_status, fulfillment_status, subtotal_price,
                          total_price, payment_gateway_names, pickup_date, created_at
                     FROM shopify_orders WHERE company_id = %(id)s
                    ORDER BY created_at DESC LIMIT 10""", p),
        })
    return _json(resultado)


def listar_cotizaciones(
    q: str | None = None,
    estado: str | None = None,
    empresa_id: str | None = None,
    desde: str | None = None,
    limite: int = 30,
) -> str:
    """Lista cotizaciones (quote_requests), más recientes primero. Filtros opcionales:
    `q` (folio CO-…, folio APRO IA AC-…, empresa o email del solicitante), `estado`
    (SOLICITADA, COTIZADA, INVOICE_SENT, ACEPTADA, PAGO_RECHAZADO, …), `empresa_id`
    (UUID) y `desde` (fecha AAAA-MM-DD)."""
    condiciones = ["TRUE"]
    params: dict[str, Any] = {"n": _limite(limite)}
    if q:
        condiciones.append(
            "(q.folio ILIKE %(like)s OR q.apro_ia_folio ILIKE %(like)s OR q.transfer_folio ILIKE %(like)s "
            "OR c.name ILIKE %(like)s OR q.requested_by_email ILIKE %(like)s)"
        )
        params["like"] = f"%{q.strip()}%"
    if estado:
        condiciones.append("q.status = %(estado)s")
        params["estado"] = estado.strip().upper()
    if empresa_id:
        condiciones.append("q.company_id::text = %(emp)s")
        params["emp"] = empresa_id.strip()
    if desde:
        condiciones.append("q.created_at >= %(desde)s::date")
        params["desde"] = desde
    return _json(filas(
        f"""SELECT q.id, q.folio, q.apro_ia_folio, q.status, q.apro_ia_status, q.payment_method,
                   q.transfer_status, c.name AS empresa, q.requested_by_name, q.requested_by_email,
                   q.draft_order_gid, q.order_gid, q.created_at,
                   (SELECT count(*) FROM quote_request_lines l WHERE l.quote_request_id = q.id) AS lineas,
                   (SELECT sum(l.quantity * coalesce(l.negotiated_unit_price, l.requested_unit_price))
                      FROM quote_request_lines l WHERE l.quote_request_id = q.id) AS neto_estimado
              FROM quote_requests q LEFT JOIN companies c ON c.id = q.company_id
             WHERE {' AND '.join(condiciones)}
             ORDER BY q.created_at DESC
             LIMIT %(n)s""",
        params,
    ))


def ver_cotizacion(id_o_folio: str) -> str:
    """Detalle de una cotización por UUID, folio (CO-NNNNNN) o folio APRO IA (AC-NNNNNN),
    con sus líneas, la empresa y el pedido de Shopify asociado si existe."""
    t = id_o_folio.strip()
    cot = filas(
        """SELECT q.*, c.name AS empresa, c.billing_rut
             FROM quote_requests q LEFT JOIN companies c ON c.id = q.company_id
            WHERE q.id::text = %(t)s OR upper(q.folio) = upper(%(t)s) OR upper(q.apro_ia_folio) = upper(%(t)s)
            LIMIT 1""",
        {"t": t},
    )
    if not cot:
        return "Cotización no encontrada."
    cotizacion = cot[0]
    lineas = filas(
        """SELECT line_number, sku, title, quantity, on_demand, requested_unit_price,
                  negotiated_unit_price, currency, comment
             FROM quote_request_lines WHERE quote_request_id = %(id)s ORDER BY line_number""",
        {"id": cotizacion["id"]},
    )
    pedido = None
    if cotizacion.get("order_gid"):
        numero = str(cotizacion["order_gid"]).rsplit("/", 1)[-1]
        pedido = filas(
            """SELECT order_name, financial_status, fulfillment_status, subtotal_price, total_price,
                      payment_gateway_names, created_at
                 FROM shopify_orders WHERE shopify_order_id = %(n)s""",
            {"n": numero},
        )
    return _json({"cotizacion": cotizacion, "lineas": lineas, "pedido": pedido})


def listar_pedidos(
    q: str | None = None,
    empresa_id: str | None = None,
    estado_pago: str | None = None,
    desde: str | None = None,
    hasta: str | None = None,
    solo_retiro: bool = False,
    limite: int = 30,
) -> str:
    """Lista pedidos de Shopify guardados en Apro Click (shopify_orders), más recientes
    primero. Filtros: `q` (número de pedido como #1155, email o empresa), `empresa_id`
    (UUID), `estado_pago` (financial_status: paid, pending, refunded, voided, …), rango
    `desde`/`hasta` (AAAA-MM-DD) y `solo_retiro`. Incluye un resumen con totales
    (subtotal_price = neto sin IVA ni despacho)."""
    condiciones = ["TRUE"]
    params: dict[str, Any] = {"n": _limite(limite)}
    if q:
        condiciones.append("(o.order_name ILIKE %(like)s OR o.email ILIKE %(like)s OR c.name ILIKE %(like)s)")
        params["like"] = f"%{q.strip()}%"
    if empresa_id:
        condiciones.append("o.company_id::text = %(emp)s")
        params["emp"] = empresa_id.strip()
    if estado_pago:
        condiciones.append("o.financial_status = %(fs)s")
        params["fs"] = estado_pago.strip().lower()
    if desde:
        condiciones.append("o.created_at >= %(desde)s::date")
        params["desde"] = desde
    if hasta:
        condiciones.append("o.created_at < (%(hasta)s::date + 1)")
        params["hasta"] = hasta
    if solo_retiro:
        condiciones.append("o.pickup_date IS NOT NULL")
    base = f"FROM shopify_orders o LEFT JOIN companies c ON c.id = o.company_id WHERE {' AND '.join(condiciones)}"
    pedidos = filas(
        f"""SELECT o.order_name, o.shopify_order_id, c.name AS empresa, o.email, o.financial_status,
                   o.fulfillment_status, o.internal_status, o.subtotal_price, o.total_price, o.currency,
                   o.payment_gateway_names, o.pickup_date, o.pickup_location, o.pickup_ready_at, o.created_at
            {base} ORDER BY o.created_at DESC LIMIT %(n)s""",
        params,
    )
    resumen = filas(
        f"SELECT count(*) AS pedidos, sum(o.subtotal_price) AS subtotal_neto, sum(o.total_price) AS total {base}",
        params,
    )
    return _json({"resumen": resumen[0] if resumen else None, "pedidos": pedidos})


# --------------------------------------------------------------------------- #
# Shopify
# --------------------------------------------------------------------------- #
_RE_GQL_STRINGS = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\])*"')
_RE_GQL_COMENTARIOS = re.compile(r"#[^\n]*")


def es_graphql_solo_lectura(query: str) -> bool:
    limpio = _RE_GQL_COMENTARIOS.sub("", _RE_GQL_STRINGS.sub('""', query))
    return not re.search(r"\b(mutation|subscription)\b", limpio)


def _credenciales_shopify() -> tuple[str, str]:
    shop = os.environ.get("SHOPIFY_SHOP", "").strip()
    token = (os.environ.get("MCP_SHOPIFY_ADMIN_TOKEN") or os.environ.get("SHOPIFY_ADMIN_TOKEN") or "").strip()
    if not shop or not token:
        raise RuntimeError("Sin credenciales de Shopify: define SHOPIFY_SHOP y MCP_SHOPIFY_ADMIN_TOKEN")
    return shop, token


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    if not es_graphql_solo_lectura(query):
        raise ConsultaRechazada("Solo se permiten consultas (query); mutations y subscriptions están bloqueadas.")
    return enviar_graphql(query, variables)


def enviar_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Envía la operación sin filtrar. Solo para las herramientas de escritura de
    ``tools_productos.py``, que arman mutations fijas; nunca con texto del cliente."""
    shop, token = _credenciales_shopify()
    version = os.environ.get("SHOPIFY_API_VERSION", "2026-04")
    req = urllib.request.Request(
        f"https://{shop}/admin/api/{version}/graphql.json",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Content-Type": "application/json", "X-Shopify-Access-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Shopify respondió {exc.code}: {exc.read()[:500]!r}") from exc


def shopify_graphql(query: str, variables: dict[str, Any] | None = None) -> str:
    """Ejecuta una consulta GraphQL de la Admin API de Shopify (tienda productiva
    aproclick.myshopify.com). SOLO queries: mutations y subscriptions se rechazan.
    Útil para datos que no están en la BD (catálogos B2B, inventario, clientes,
    metafields como aproclick.stock o aproclick.credito)."""
    return _json(graphql(query, variables))


def shopify_buscar_productos(q: str, limite: int = 10) -> str:
    """Busca variantes en Shopify por SKU, título o código de barras (sintaxis de
    búsqueda de Shopify, p. ej. `sku:00012345` o `title:*polar*`; un código suelto se
    toma como SKU). Devuelve precio, inventario y metafield aproclick.stock."""
    termino = q.strip()
    if ":" not in termino and re.fullmatch(r"[0-9A-Za-z\-_.]+", termino) and any(ch.isdigit() for ch in termino):
        termino = f"sku:{termino}"
    return _json(graphql(
        """query($q: String!, $n: Int!) {
             productVariants(first: $n, query: $q) {
               nodes {
                 id sku title barcode price compareAtPrice inventoryQuantity
                 stock: metafield(namespace: "aproclick", key: "stock") { value }
                 product { id title handle status vendor productType }
               }
             }
           }""",
        {"q": termino, "n": max(1, min(limite, 50))},
    ))


_CAMPOS_PEDIDO = """
  id name createdAt displayFinancialStatus displayFulfillmentStatus cancelledAt
  email tags note paymentGatewayNames statusPageUrl
  customAttributes { key value }
  currentSubtotalPriceSet { shopMoney { amount currencyCode } }
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  totalOutstandingSet { shopMoney { amount } }
  purchasingEntity { ... on PurchasingCompany { company { id name } location { id name } } }
  shippingLines(first: 5) { nodes { title originalPriceSet { shopMoney { amount } } } }
  lineItems(first: 100) { nodes { sku title quantity currentQuantity
    originalUnitPriceSet { shopMoney { amount } } discountedUnitPriceSet { shopMoney { amount } } } }
  fulfillmentOrders(first: 10) { nodes { id status deliveryMethod { methodType } } }
"""


def shopify_ver_pedido(nombre_o_id: str) -> str:
    """Pedido de Shopify por número (#1155 o 1155) o ID numérico/GID: estado de pago y
    preparación, líneas, descuentos, medio de pago, etiquetas, nota, atributos
    (fecha_retiro, etc.), empresa B2B y fulfillment orders."""
    t = nombre_o_id.strip()
    if t.startswith("gid://") or (t.isdigit() and len(t) > 8):
        gid = t if t.startswith("gid://") else f"gid://shopify/Order/{t}"
        return _json(graphql(f"query($id: ID!) {{ order(id: $id) {{ {_CAMPOS_PEDIDO} }} }}", {"id": gid}))
    return _json(graphql(
        f"query($q: String!) {{ orders(first: 1, query: $q) {{ nodes {{ {_CAMPOS_PEDIDO} }} }} }}",
        {"q": f"name:#{t.lstrip('#')}"},
    ))


def shopify_ver_empresa(shopify_company_id: str) -> str:
    """Empresa B2B en Shopify por ID numérico o GID: contactos, metafield
    aproclick.credito, ubicaciones con catálogos y condiciones de pago, y totales."""
    t = shopify_company_id.strip()
    gid = t if t.startswith("gid://") else f"gid://shopify/Company/{t}"
    return _json(graphql(
        """query($id: ID!) {
             company(id: $id) {
               id name externalId createdAt ordersCount { count } totalSpent { amount currencyCode }
               credito: metafield(namespace: "aproclick", key: "credito") { value }
               mainContact { customer { id email firstName lastName phone } }
               contacts(first: 20) { nodes { customer { id email firstName lastName } } }
               locations(first: 20) {
                 nodes {
                   id name
                   buyerExperienceConfiguration { paymentTermsTemplate { name } checkoutToDraft editableShippingAddress }
                   catalogs(first: 5) { nodes { id title status } }
                   shippingAddress { address1 city zoneCode }
                 }
               }
             }
           }""",
        {"id": gid},
    ))


HERRAMIENTAS: list[Callable[..., str]] = [
    esquema_bd,
    consultar_sql,
    buscar_empresas,
    ver_empresa,
    listar_cotizaciones,
    ver_cotizacion,
    listar_pedidos,
    shopify_graphql,
    shopify_buscar_productos,
    shopify_ver_pedido,
    shopify_ver_empresa,
]
