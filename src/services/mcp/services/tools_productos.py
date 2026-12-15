"""Herramientas de productos, colecciones y canales de venta (Admin API de Shopify).

A diferencia de ``tools.py``, estas herramientas exigen un permiso por usuario
(``users.mcp_permissions``, migración 036), que ``handlers/app.py`` revisa antes de
ejecutarlas:

  - ``read_products``: ver productos, colecciones y canales de venta.
  - ``write_products``: crear, editar y eliminar productos, variantes y colecciones,
    y publicarlos o despublicarlos en canales de venta.
  - ``write_price_lists``: ver las listas de precio de los catálogos B2B y fijar o
    quitar precios fijos por variante (``priceListFixedPricesAdd``/``Delete``).

Las mutations son fijas (el cliente solo manda variables), así que el filtro de
solo lectura de ``shopify_graphql`` sigue intacto. Tienda productiva
(aproclick.myshopify.com): cada cambio es real y queda en el log de CloudWatch con el
usuario que lo pidió. Publicar o despublicar requiere los scopes
``read_publications``/``write_publications`` en la app de Shopify.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from services.tools import ConsultaRechazada, _json, enviar_graphql

LEER = "read_products"
ESCRIBIR = "write_products"
PRECIOS = "write_price_lists"
MAX_IDS = 250
MAX_VARIANTES = 100


class ErrorShopify(ValueError):
    """Shopify rechazó la operación (``errors`` o ``userErrors``); mensaje apto para el cliente."""


def _herramienta(permiso: str, *, lectura: bool = False, destructiva: bool = False):
    def marcar(fn: Callable[..., str]) -> Callable[..., str]:
        fn.permiso = permiso  # type: ignore[attr-defined]
        fn.lectura = lectura  # type: ignore[attr-defined]
        fn.destructiva = destructiva  # type: ignore[attr-defined]
        return fn

    return marcar


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def gid(valor: str, tipo: str) -> str:
    """``123`` → ``gid://shopify/<tipo>/123``; un GID se valida contra el tipo."""
    t = str(valor or "").strip()
    if t.isdigit():
        return f"gid://shopify/{tipo}/{t}"
    if re.fullmatch(rf"gid://shopify/{tipo}/\d+", t):
        return t
    raise ConsultaRechazada(f"ID de {tipo} inválido: {valor!r}. Usa el número o el GID gid://shopify/{tipo}/….")


def _gids(valores: list[str], tipo: str) -> list[str]:
    if not valores:
        raise ConsultaRechazada(f"Indica al menos un ID de {tipo}.")
    if len(valores) > MAX_IDS:
        raise ConsultaRechazada(f"Máximo {MAX_IDS} IDs por llamada.")
    return [gid(v, tipo) for v in valores]


def _gid_publicable(valor: str) -> str:
    t = str(valor or "").strip()
    if re.fullmatch(r"gid://shopify/(Product|Collection)/\d+", t):
        return t
    raise ConsultaRechazada("Indica el GID completo del producto o la colección (gid://shopify/Product/… o /Collection/…).")


def _ejecutar(query: str, variables: dict[str, Any], raiz: str | None = None) -> dict[str, Any]:
    """Envía la operación y falla con un mensaje claro ante ``errors`` o ``userErrors``."""
    resp = enviar_graphql(query, variables)
    errores = resp.get("errors")
    if errores:
        mensajes = "; ".join(str(e.get("message", e)) for e in errores) if isinstance(errores, list) else str(errores)
        if "access denied" in mensajes.lower() or "publications" in mensajes.lower():
            mensajes += " (¿falta un scope en la app de Shopify? Ver README del servicio mcp)"
        raise ErrorShopify(f"Shopify rechazó la operación: {mensajes}")
    data = resp.get("data") or {}
    if raiz is None:
        return data
    resultado = data.get(raiz) or {}
    user_errors = resultado.get("userErrors") or []
    if user_errors:
        detalle = "; ".join(
            f"{'.'.join(map(str, e.get('field') or [])) or 'general'}: {e.get('message')}" for e in user_errors
        )
        raise ErrorShopify(f"Shopify rechazó {raiz}: {detalle}")
    return resultado


def _sin_id(datos: dict[str, Any], que: str) -> dict[str, Any]:
    if not isinstance(datos, dict) or not datos:
        raise ConsultaRechazada(f"Faltan los datos de {que}.")
    if "id" in datos:
        raise ConsultaRechazada(f"Para crear {que} no se envía `id`; para editar usa la herramienta de actualizar.")
    return datos


_PUBLICACIONES = "resourcePublications(first: 30) { nodes { isPublished publication { id catalog { title } } } }"


def _con_canales(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Lee con los canales de venta; si la app aún no tiene ``read_publications``, repite
    la consulta sin ellos para no dejar sin respuesta el resto de los datos."""
    try:
        return _ejecutar(query, variables)
    except ErrorShopify as exc:
        if "read_publications" not in str(exc):
            raise
        datos = _ejecutar(query.replace(_PUBLICACIONES, ""), variables)
        return {**datos, "aviso": "Sin canales de venta: la app de Shopify aún no tiene el scope read_publications."}


# --------------------------------------------------------------------------- #
# Lectura (read_products)
# --------------------------------------------------------------------------- #
@_herramienta(LEER, lectura=True)
def shopify_listar_productos(q: str | None = None, limite: int = 20) -> str:
    """[Requiere permiso read_products] Lista productos de Shopify, los editados más
    recientemente primero. `q` usa la sintaxis de búsqueda de Shopify (`title:*guante*`,
    `status:draft`, `vendor:Ninja`, `tag:oferta`, `sku:0001…`). Máximo 100."""
    return _json(_ejecutar(
        """query($q: String, $n: Int!) {
             products(first: $n, query: $q, sortKey: UPDATED_AT, reverse: true) {
               nodes { id title handle status vendor productType tags totalInventory updatedAt
                       variantsCount { count } }
             }
           }""",
        {"q": q or None, "n": max(1, min(int(limite), 100))},
    ))


@_herramienta(LEER, lectura=True)
def shopify_ver_producto(id_o_handle: str) -> str:
    """[Requiere permiso read_products] Producto por ID numérico, GID o handle: datos,
    opciones, SEO, variantes (SKU, precio, inventario, aproclick.stock), colecciones y
    canales de venta donde está publicado."""
    t = id_o_handle.strip()
    campos = f"""id title handle status vendor productType tags descriptionHtml createdAt updatedAt
      options {{ id name values }} seo {{ title description }}
      variants(first: 100) {{ nodes {{ id sku title barcode price compareAtPrice inventoryQuantity
        selectedOptions {{ name value }}
        stock: metafield(namespace: "aproclick", key: "stock") {{ value }} }} }}
      collections(first: 30) {{ nodes {{ id title handle }} }}
      {_PUBLICACIONES}"""
    if t.isdigit() or t.startswith("gid://"):
        return _json(_con_canales(f"query($id: ID!) {{ product(id: $id) {{ {campos} }} }}",
                                  {"id": gid(t, "Product")}))
    return _json(_con_canales(f"query($q: String!) {{ products(first: 1, query: $q) {{ nodes {{ {campos} }} }} }}",
                              {"q": f"handle:{t}"}))


@_herramienta(LEER, lectura=True)
def shopify_listar_colecciones(q: str | None = None, limite: int = 50) -> str:
    """[Requiere permiso read_products] Lista colecciones por título. `q` usa la sintaxis
    de búsqueda de Shopify (`title:*guantes*`, `handle:ofertas`). `reglas` no nulo =
    colección automática (por condiciones); nulo = manual. Máximo 250."""
    return _json(_ejecutar(
        """query($q: String, $n: Int!) {
             collections(first: $n, query: $q, sortKey: TITLE) {
               nodes { id title handle updatedAt productsCount { count } reglas: ruleSet { appliedDisjunctively } }
             }
           }""",
        {"q": q or None, "n": max(1, min(int(limite), 250))},
    ))


@_herramienta(LEER, lectura=True)
def shopify_ver_coleccion(coleccion_id: str, limite_productos: int = 50) -> str:
    """[Requiere permiso read_products] Colección por ID o GID: datos, SEO, reglas (si es
    automática), productos (hasta `limite_productos`, máx. 250) y canales de venta."""
    return _json(_con_canales(
        f"""query($id: ID!, $n: Int!) {{
              collection(id: $id) {{
                id title handle descriptionHtml sortOrder updatedAt templateSuffix
                seo {{ title description }}
                ruleSet {{ appliedDisjunctively rules {{ column relation condition }} }}
                productsCount {{ count }}
                products(first: $n) {{ nodes {{ id title handle status }} }}
                {_PUBLICACIONES}
              }}
            }}""",
        {"id": gid(coleccion_id, "Collection"), "n": max(1, min(int(limite_productos), 250))},
    ))


@_herramienta(LEER, lectura=True)
def shopify_listar_canales() -> str:
    """[Requiere permiso read_products] Canales de venta (publicaciones) de la tienda:
    tienda online, otros canales y los catálogos B2B que tienen publicación propia. El
    `id` (gid://shopify/Publication/…) es el que usan shopify_publicar y
    shopify_despublicar. `autoPublish` = los productos nuevos entran solos."""
    return _json(_ejecutar(
        """query { publications(first: 50) { nodes {
             id autoPublish catalog { __typename id title status } } } }""",
        {},
    ))


# --------------------------------------------------------------------------- #
# Productos (write_products)
# --------------------------------------------------------------------------- #
@_herramienta(ESCRIBIR)
def shopify_crear_producto(producto: dict[str, Any]) -> str:
    """[Requiere permiso write_products] Crea un producto en la tienda PRODUCTIVA con
    `productSet` (ProductSetInput de la Admin API 2026-04), con opciones y variantes en
    una sola llamada. Conviene crearlo en `"status": "DRAFT"` y activarlo después.
    Ejemplo: {"title": "Guante X", "status": "DRAFT", "vendor": "Ninja",
    "productType": "Guantes", "tags": ["epp"], "descriptionHtml": "<p>…</p>",
    "productOptions": [{"name": "Talla", "values": [{"name": "M"}, {"name": "L"}]}],
    "variants": [{"optionValues": [{"optionName": "Talla", "name": "M"}], "sku": "0001",
    "price": "1990"}, {"optionValues": [{"optionName": "Talla", "name": "L"}],
    "sku": "0002", "price": "1990"}]}. Sin opciones: "productOptions":
    [{"name": "Title", "values": [{"name": "Default Title"}]}] y una variante con
    optionValues [{"optionName": "Title", "name": "Default Title"}]. Los precios son
    los de la tienda (B2C/base); los catálogos B2B aplican su propia lista de precios."""
    resultado = _ejecutar(
        """mutation($input: ProductSetInput!) {
             productSet(synchronous: true, input: $input) {
               product { id title handle status variants(first: 100) { nodes { id sku price } } }
               userErrors { field message code }
             }
           }""",
        {"input": _sin_id(producto, "un producto")},
        "productSet",
    )
    return _json(resultado.get("product"))


@_herramienta(ESCRIBIR)
def shopify_actualizar_producto(producto_id: str, cambios: dict[str, Any]) -> str:
    """[Requiere permiso write_products] Edita campos de un producto con `productUpdate`
    (ProductUpdateInput): title, handle, descriptionHtml, vendor, productType, tags
    (reemplaza la lista), status (ACTIVE, DRAFT, ARCHIVED), seo {title, description},
    templateSuffix, metafields. Solo cambia lo que se envía. Precios, SKU e inventario
    van por shopify_actualizar_variantes."""
    if not isinstance(cambios, dict) or not cambios:
        raise ConsultaRechazada("Indica al menos un campo a cambiar.")
    resultado = _ejecutar(
        """mutation($product: ProductUpdateInput!) {
             productUpdate(product: $product) { product { id title handle status tags } userErrors { field message } }
           }""",
        {"product": {**cambios, "id": gid(producto_id, "Product")}},
        "productUpdate",
    )
    return _json(resultado.get("product"))


@_herramienta(ESCRIBIR, destructiva=True)
def shopify_eliminar_producto(producto_id: str) -> str:
    """[Requiere permiso write_products] ELIMINA un producto de la tienda productiva, con
    todas sus variantes. No se puede deshacer: si solo hay que ocultarlo, usa
    shopify_actualizar_producto con status ARCHIVED o DRAFT. Confirma con el usuario antes."""
    resultado = _ejecutar(
        """mutation($id: ID!) { productDelete(input: {id: $id}) { deletedProductId userErrors { field message } } }""",
        {"id": gid(producto_id, "Product")},
        "productDelete",
    )
    return _json({"eliminado": resultado.get("deletedProductId")})


def _variantes(variantes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not variantes or not isinstance(variantes, list):
        raise ConsultaRechazada("Indica al menos una variante.")
    if len(variantes) > MAX_VARIANTES:
        raise ConsultaRechazada(f"Máximo {MAX_VARIANTES} variantes por llamada.")
    return variantes


@_herramienta(ESCRIBIR)
def shopify_crear_variantes(producto_id: str, variantes: list[dict[str, Any]]) -> str:
    """[Requiere permiso write_products] Agrega variantes a un producto existente
    (`productVariantsBulkCreate`, ProductVariantsBulkInput). Cada variante: optionValues
    [{"optionName": "Talla", "name": "XL"}], price, compareAtPrice, barcode,
    inventoryItem {"sku": "0003", "tracked": true}. Si el producto solo tenía la variante
    por defecto, esta se reemplaza. Máximo 100 por llamada."""
    resultado = _ejecutar(
        """mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
             productVariantsBulkCreate(productId: $productId, variants: $variants, strategy: REMOVE_STANDALONE_VARIANT) {
               productVariants { id sku title price } userErrors { field message code }
             }
           }""",
        {"productId": gid(producto_id, "Product"), "variants": _variantes(variantes)},
        "productVariantsBulkCreate",
    )
    return _json(resultado.get("productVariants"))


@_herramienta(ESCRIBIR)
def shopify_actualizar_variantes(producto_id: str, variantes: list[dict[str, Any]]) -> str:
    """[Requiere permiso write_products] Edita variantes de un producto
    (`productVariantsBulkUpdate`). Cada una con su `id` (gid://shopify/ProductVariant/…)
    y solo los campos a cambiar: price, compareAtPrice, barcode, taxable,
    inventoryItem {"sku": "…", "tracked": true}, optionValues. Máximo 100 por llamada.
    No cambia stock (inventario) ni el metafield aproclick.stock."""
    for v in _variantes(variantes):
        if not isinstance(v, dict) or not v.get("id"):
            raise ConsultaRechazada("Cada variante debe traer su `id`.")
        v["id"] = gid(v["id"], "ProductVariant")
    resultado = _ejecutar(
        """mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
             productVariantsBulkUpdate(productId: $productId, variants: $variants) {
               productVariants { id sku title price compareAtPrice } userErrors { field message code }
             }
           }""",
        {"productId": gid(producto_id, "Product"), "variants": variantes},
        "productVariantsBulkUpdate",
    )
    return _json(resultado.get("productVariants"))


@_herramienta(ESCRIBIR, destructiva=True)
def shopify_eliminar_variantes(producto_id: str, variante_ids: list[str]) -> str:
    """[Requiere permiso write_products] ELIMINA variantes de un producto. No se puede
    deshacer. Confirma con el usuario antes."""
    resultado = _ejecutar(
        """mutation($productId: ID!, $variantsIds: [ID!]!) {
             productVariantsBulkDelete(productId: $productId, variantsIds: $variantsIds) {
               product { id variantsCount { count } } userErrors { field message code }
             }
           }""",
        {"productId": gid(producto_id, "Product"), "variantsIds": _gids(variante_ids, "ProductVariant")},
        "productVariantsBulkDelete",
    )
    return _json(resultado.get("product"))


# --------------------------------------------------------------------------- #
# Colecciones (write_products)
# --------------------------------------------------------------------------- #
@_herramienta(ESCRIBIR)
def shopify_crear_coleccion(coleccion: dict[str, Any]) -> str:
    """[Requiere permiso write_products] Crea una colección (`collectionCreate`,
    CollectionInput de la API 2026-04): title, handle, descriptionHtml, sortOrder
    (MANUAL, BEST_SELLING, ALPHA_ASC, PRICE_ASC, CREATED_DESC, …), seo, templateSuffix.
    Manual: "products": ["gid://shopify/Product/…"]. Automática: "ruleSet":
    {"appliedDisjunctively": false, "rules": [{"column": "TAG", "relation": "EQUALS",
    "condition": "epp"}]}. Nace sin publicar: publícala con shopify_publicar."""
    datos = _sin_id(coleccion, "una colección")
    if datos.get("products"):
        datos = {**datos, "products": _gids(datos["products"], "Product")}
    resultado = _ejecutar(
        """mutation($input: CollectionInput!) {
             collectionCreate(input: $input) { collection { id title handle productsCount { count } } userErrors { field message } }
           }""",
        {"input": datos},
        "collectionCreate",
    )
    return _json(resultado.get("collection"))


@_herramienta(ESCRIBIR)
def shopify_actualizar_coleccion(coleccion_id: str, cambios: dict[str, Any]) -> str:
    """[Requiere permiso write_products] Edita una colección (`collectionUpdate`,
    CollectionInput): title, handle, descriptionHtml, sortOrder, seo, templateSuffix,
    ruleSet (reemplaza las reglas de una automática). Para sumar o quitar productos de una
    manual usa shopify_agregar_productos_a_coleccion / shopify_quitar_productos_de_coleccion."""
    if not isinstance(cambios, dict) or not cambios:
        raise ConsultaRechazada("Indica al menos un campo a cambiar.")
    if "products" in cambios:
        raise ConsultaRechazada("Para productos usa shopify_agregar_productos_a_coleccion o shopify_quitar_productos_de_coleccion.")
    resultado = _ejecutar(
        """mutation($input: CollectionInput!) {
             collectionUpdate(input: $input) { collection { id title handle } job { id done } userErrors { field message } }
           }""",
        {"input": {**cambios, "id": gid(coleccion_id, "Collection")}},
        "collectionUpdate",
    )
    return _json({"coleccion": resultado.get("collection"), "job": resultado.get("job")})


@_herramienta(ESCRIBIR, destructiva=True)
def shopify_eliminar_coleccion(coleccion_id: str) -> str:
    """[Requiere permiso write_products] ELIMINA una colección (los productos no se
    borran). No se puede deshacer. Confirma con el usuario antes."""
    resultado = _ejecutar(
        """mutation($id: ID!) { collectionDelete(input: {id: $id}) { deletedCollectionId userErrors { field message } } }""",
        {"id": gid(coleccion_id, "Collection")},
        "collectionDelete",
    )
    return _json({"eliminada": resultado.get("deletedCollectionId")})


@_herramienta(ESCRIBIR)
def shopify_agregar_productos_a_coleccion(coleccion_id: str, producto_ids: list[str]) -> str:
    """[Requiere permiso write_products] Agrega productos a una colección MANUAL (máx. 250
    por llamada). En una automática los productos entran por sus reglas."""
    resultado = _ejecutar(
        """mutation($id: ID!, $productIds: [ID!]!) {
             collectionAddProducts(id: $id, productIds: $productIds) {
               collection { id title productsCount { count } } userErrors { field message }
             }
           }""",
        {"id": gid(coleccion_id, "Collection"), "productIds": _gids(producto_ids, "Product")},
        "collectionAddProducts",
    )
    return _json(resultado.get("collection"))


@_herramienta(ESCRIBIR)
def shopify_quitar_productos_de_coleccion(coleccion_id: str, producto_ids: list[str]) -> str:
    """[Requiere permiso write_products] Quita productos de una colección MANUAL (máx. 250
    por llamada; los productos no se borran). Shopify lo procesa en segundo plano: la
    respuesta trae el job."""
    resultado = _ejecutar(
        """mutation($id: ID!, $productIds: [ID!]!) {
             collectionRemoveProducts(id: $id, productIds: $productIds) { job { id done } userErrors { field message } }
           }""",
        {"id": gid(coleccion_id, "Collection"), "productIds": _gids(producto_ids, "Product")},
        "collectionRemoveProducts",
    )
    return _json({"job": resultado.get("job")})


# --------------------------------------------------------------------------- #
# Canales de venta (write_products + scope write_publications en la app)
# --------------------------------------------------------------------------- #
def _publicacion(recurso_id: str, canal_ids: list[str], mutation: str) -> str:
    resultado = _ejecutar(
        f"""mutation($id: ID!, $input: [PublicationInput!]!) {{
              {mutation}(id: $id, input: $input) {{
                publishable {{ ... on Product {{ id title }} ... on Collection {{ id title }} }}
                userErrors {{ field message }}
              }}
            }}""",
        {"id": _gid_publicable(recurso_id),
         "input": [{"publicationId": p} for p in _gids(canal_ids, "Publication")]},
        mutation,
    )
    return _json(resultado.get("publishable"))


@_herramienta(ESCRIBIR)
def shopify_publicar(recurso_id: str, canal_ids: list[str]) -> str:
    """[Requiere permiso write_products] Publica un producto o una colección (GID
    completo) en uno o más canales de venta. Los IDs de canal (gid://shopify/Publication/…)
    salen de shopify_listar_canales."""
    return _publicacion(recurso_id, canal_ids, "publishablePublish")


@_herramienta(ESCRIBIR)
def shopify_despublicar(recurso_id: str, canal_ids: list[str]) -> str:
    """[Requiere permiso write_products] Quita un producto o una colección (GID completo)
    de uno o más canales de venta, sin borrarlo. Si se quita de la publicación de un
    catálogo B2B, las empresas de ese catálogo dejan de verlo."""
    return _publicacion(recurso_id, canal_ids, "publishableUnpublish")


# --------------------------------------------------------------------------- #
# Listas de precio de los catálogos (write_price_lists)
# --------------------------------------------------------------------------- #
@_herramienta(PRECIOS, lectura=True)
def shopify_listar_listas_precio() -> str:
    """[Requiere permiso write_price_lists] Listas de precio de la tienda con su catálogo
    (B2B: PYME, Empresa-Distribuidor (Mediana), Gran Empresa), moneda, ajuste porcentual
    sobre el precio base (`parent.adjustment`, hoy 0 %) y cuántos precios fijos tiene
    (en los catálogos B2B, casi todas las variantes: los carga la lista de precios B2B).
    El `id` (gid://shopify/PriceList/…) es el que usan las demás herramientas de precios."""
    return _json(_ejecutar(
        """query($n: Int!) { priceLists(first: $n) { nodes {
             id name currency fixedPricesCount
             parent { adjustment { type value } }
             catalog { id title status } } } }""",
        {"n": 100},
    ))


@_herramienta(PRECIOS, lectura=True)
def shopify_ver_precios_fijos(lista_precio_id: str, producto_id: str | None = None, limite: int = 100) -> str:
    """[Requiere permiso write_price_lists] Precios FIJOS de una lista de precio,
    opcionalmente solo los de un producto (`producto_id`, número o GID). Consúltalo SIEMPRE
    antes de fijar precios y guarda los valores: revertir = volver a fijar el precio
    anterior con shopify_fijar_precios. Máximo 250."""
    query = f"product_id:{gid(producto_id, 'Product').rsplit('/', 1)[1]}" if producto_id else None
    return _json(_ejecutar(
        """query($id: ID!, $n: Int!, $q: String) {
             priceList(id: $id) {
               id name currency fixedPricesCount catalog { title }
               prices(first: $n, originType: FIXED, query: $q) { nodes {
                 price { amount currencyCode } compareAtPrice { amount currencyCode }
                 variant { id sku title product { id title } } } }
             }
           }""",
        {"id": gid(lista_precio_id, "PriceList"), "n": max(1, min(int(limite), 250)), "q": query},
    ))


def _moneda_lista(lista_gid: str) -> dict[str, Any]:
    lista = _ejecutar("query($id: ID!) { priceList(id: $id) { id name currency catalog { title } } }",
                      {"id": lista_gid}).get("priceList")
    if not lista:
        raise ConsultaRechazada(f"No existe la lista de precio {lista_gid}. Revisa shopify_listar_listas_precio.")
    return lista


def _monto(valor: Any, campo: str) -> str:
    try:
        monto = float(str(valor).strip())
    except (TypeError, ValueError):
        raise ConsultaRechazada(f"{campo} inválido: {valor!r}. Usa un número, p. ej. \"12990\".") from None
    if monto < 0:
        raise ConsultaRechazada(f"{campo} no puede ser negativo.")
    return str(valor).strip()


@_herramienta(PRECIOS)
def shopify_fijar_precios(lista_precio_id: str, precios: list[dict[str, Any]]) -> str:
    """[Requiere permiso write_price_lists] Fija precios por variante en la lista de
    precio de un catálogo (`priceListFixedPricesAdd`), en la tienda PRODUCTIVA: las
    empresas de ese catálogo pasan a ver ese precio. Si la variante ya tenía precio fijo
    (lo normal en los catálogos B2B), se reemplaza. Cada precio: {"variante_id": "…" (número
    o GID de ProductVariant), "precio": "12990", "precio_comparacion": "14990" (opcional)},
    en la moneda de la lista (CLP; precios netos como el resto del catálogo B2B). Máximo
    250 por llamada. Antes de llamarla, consulta shopify_ver_precios_fijos y guarda los
    precios anteriores: revertir = volver a llamarla con esos valores. Confirma con el
    usuario antes. Nota: la carga de la lista de precios B2B (Excel del panel) vuelve a
    fijar los precios de todas sus variantes y pisa lo que se haya cambiado aquí."""
    if not precios or not isinstance(precios, list):
        raise ConsultaRechazada("Indica al menos un precio.")
    if len(precios) > MAX_IDS:
        raise ConsultaRechazada(f"Máximo {MAX_IDS} precios por llamada.")
    validados = []
    for p in precios:
        if not isinstance(p, dict) or not p.get("variante_id") or p.get("precio") in (None, ""):
            raise ConsultaRechazada("Cada precio debe traer `variante_id` y `precio`.")
        comparacion = p.get("precio_comparacion")
        validados.append((gid(p["variante_id"], "ProductVariant"), _monto(p["precio"], "precio"),
                          None if comparacion in (None, "") else _monto(comparacion, "precio_comparacion")))
    # La moneda sale de la lista (y de paso se confirma que existe) antes de escribir.
    lista = _moneda_lista(gid(lista_precio_id, "PriceList"))
    moneda = lista["currency"]
    entradas = []
    for variante, precio, comparacion in validados:
        entrada: dict[str, Any] = {"variantId": variante, "price": {"amount": precio, "currencyCode": moneda}}
        if comparacion is not None:
            entrada["compareAtPrice"] = {"amount": comparacion, "currencyCode": moneda}
        entradas.append(entrada)
    resultado = _ejecutar(
        """mutation($priceListId: ID!, $prices: [PriceListPriceInput!]!) {
             priceListFixedPricesAdd(priceListId: $priceListId, prices: $prices) {
               prices { price { amount currencyCode } compareAtPrice { amount } variant { id sku } }
               userErrors { field message code }
             }
           }""",
        {"priceListId": lista["id"], "prices": entradas},
        "priceListFixedPricesAdd",
    )
    return _json({"lista": {"id": lista["id"], "nombre": lista["name"], "catalogo": (lista.get("catalog") or {}).get("title")},
                  "fijados": resultado.get("prices")})


@_herramienta(PRECIOS, destructiva=True)
def shopify_quitar_precios_fijos(lista_precio_id: str, variante_ids: list[str]) -> str:
    """[Requiere permiso write_price_lists] Quita precios fijos de una lista de precio
    (`priceListFixedPricesDelete`), en la tienda PRODUCTIVA: esas variantes pasan al
    precio que da el ajuste porcentual de la lista, hoy 0 %, o sea el precio BASE de la
    tienda (no el precio B2B). Úsala solo para revertir un precio fijado a una variante
    que NO tenía precio fijo antes; si lo tenía, revierte volviendo a fijar el valor
    anterior con shopify_fijar_precios. Máximo 250 por llamada. Confirma con el usuario
    antes."""
    resultado = _ejecutar(
        """mutation($priceListId: ID!, $variantIds: [ID!]!) {
             priceListFixedPricesDelete(priceListId: $priceListId, variantIds: $variantIds) {
               deletedFixedPriceVariantIds userErrors { field message code }
             }
           }""",
        {"priceListId": gid(lista_precio_id, "PriceList"), "variantIds": _gids(variante_ids, "ProductVariant")},
        "priceListFixedPricesDelete",
    )
    return _json({"quitados": resultado.get("deletedFixedPriceVariantIds")})


HERRAMIENTAS: list[Callable[..., str]] = [
    shopify_listar_productos,
    shopify_ver_producto,
    shopify_listar_colecciones,
    shopify_ver_coleccion,
    shopify_listar_canales,
    shopify_crear_producto,
    shopify_actualizar_producto,
    shopify_eliminar_producto,
    shopify_crear_variantes,
    shopify_actualizar_variantes,
    shopify_eliminar_variantes,
    shopify_crear_coleccion,
    shopify_actualizar_coleccion,
    shopify_eliminar_coleccion,
    shopify_agregar_productos_a_coleccion,
    shopify_quitar_productos_de_coleccion,
    shopify_publicar,
    shopify_despublicar,
    shopify_listar_listas_precio,
    shopify_ver_precios_fijos,
    shopify_fijar_precios,
    shopify_quitar_precios_fijos,
]
