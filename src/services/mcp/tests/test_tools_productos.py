"""Herramientas de productos, colecciones y canales: permisos y armado de mutations."""
from __future__ import annotations

import pytest

from services import tools, tools_productos as tp
from services.tools import ConsultaRechazada
from services.usuarios import ServicioUsuarios


class _Bd:
    def __init__(self, permisos):
        self.fila = {"id": "u1", "email": "carbi@x.cl", "given_name": "C", "family_name": "", "role": "MCP",
                     "status": "ACTIVE", "mcp_permissions": permisos}

    def buscar(self, columna, valor):
        return self.fila


@pytest.fixture
def shopify(monkeypatch):
    llamadas = []
    respuestas = []

    def enviar(query, variables=None):
        llamadas.append((query, variables))
        return respuestas.pop(0) if respuestas else {"data": {}}

    monkeypatch.setattr(tp, "enviar_graphql", enviar)
    return llamadas, respuestas


def test_permisos_del_usuario():
    u = ServicioUsuarios(cognito=object(), bd=_Bd(["read_products", "WRITE_PRODUCTS", "otro"])).vigente("u1")
    assert u.permisos == frozenset({"read_products", "write_products"})
    assert u.tiene("write_products")
    sin = ServicioUsuarios(cognito=object(), bd=_Bd(None)).vigente("u1")
    assert sin.permisos == frozenset() and not sin.tiene("read_products")


def test_marcas_de_permiso():
    for fn in tp.HERRAMIENTAS:
        assert fn.permiso in {tp.LEER, tp.ESCRIBIR}, fn.__name__
        assert fn.__doc__.startswith(f"[Requiere permiso {fn.permiso}]"), fn.__name__
        assert fn.lectura == (fn.permiso == tp.LEER), fn.__name__
    destructivas = {fn.__name__ for fn in tp.HERRAMIENTAS if fn.destructiva}
    assert destructivas == {"shopify_eliminar_producto", "shopify_eliminar_variantes", "shopify_eliminar_coleccion"}
    # Las herramientas generales siguen sin permiso extra.
    assert not any(getattr(fn, "permiso", None) for fn in tools.HERRAMIENTAS)


def test_gid():
    assert tp.gid("123", "Product") == "gid://shopify/Product/123"
    assert tp.gid("gid://shopify/Collection/9", "Collection") == "gid://shopify/Collection/9"
    with pytest.raises(ConsultaRechazada):
        tp.gid("gid://shopify/Collection/9", "Product")
    with pytest.raises(ConsultaRechazada):
        tp.gid("abc", "Product")


def test_shopify_graphql_sigue_bloqueando_mutations():
    with pytest.raises(ConsultaRechazada):
        tools.shopify_graphql('mutation { productDelete(input: {id: "gid://shopify/Product/1"}) { deletedProductId } }')


def test_crear_producto_no_acepta_id(shopify):
    with pytest.raises(ConsultaRechazada):
        tp.shopify_crear_producto({"id": "gid://shopify/Product/1", "title": "x"})
    assert shopify[0] == []


def test_crear_producto(shopify):
    llamadas, respuestas = shopify
    respuestas.append({"data": {"productSet": {"product": {"id": "gid://shopify/Product/5"}, "userErrors": []}}})
    assert "Product/5" in tp.shopify_crear_producto({"title": "Guante", "status": "DRAFT"})
    query, variables = llamadas[0]
    assert "productSet(synchronous: true" in query
    assert variables == {"input": {"title": "Guante", "status": "DRAFT"}}


def test_user_errors(shopify):
    _, respuestas = shopify
    respuestas.append({"data": {"productUpdate": {"product": None,
                                                  "userErrors": [{"field": ["handle"], "message": "ya existe"}]}}})
    with pytest.raises(tp.ErrorShopify, match="handle: ya existe"):
        tp.shopify_actualizar_producto("1", {"handle": "x"})


def test_errores_de_acceso(shopify):
    _, respuestas = shopify
    respuestas.append({"errors": [{"message": "Access denied for publications field."}]})
    with pytest.raises(tp.ErrorShopify, match="scope"):
        tp.shopify_listar_canales()


def test_actualizar_variantes_exige_id(shopify):
    with pytest.raises(ConsultaRechazada):
        tp.shopify_actualizar_variantes("1", [{"price": "10"}])
    llamadas, respuestas = shopify
    respuestas.append({"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}})
    tp.shopify_actualizar_variantes("1", [{"id": "77", "price": "10"}])
    assert llamadas[0][1]["variants"] == [{"id": "gid://shopify/ProductVariant/77", "price": "10"}]


def test_coleccion_y_publicacion(shopify):
    llamadas, respuestas = shopify
    respuestas.append({"data": {"collectionCreate": {"collection": {"id": "c"}, "userErrors": []}}})
    tp.shopify_crear_coleccion({"title": "EPP", "products": ["10"]})
    assert llamadas[0][1]["input"]["products"] == ["gid://shopify/Product/10"]
    with pytest.raises(ConsultaRechazada):
        tp.shopify_actualizar_coleccion("1", {"products": ["10"]})
    with pytest.raises(ConsultaRechazada):
        tp.shopify_publicar("10", ["1"])  # sin GID no se sabe si es producto o colección
    respuestas.append({"data": {"publishablePublish": {"publishable": {"id": "p"}, "userErrors": []}}})
    tp.shopify_publicar("gid://shopify/Product/10", ["323118727352"])
    assert llamadas[-1][1]["input"] == [{"publicationId": "gid://shopify/Publication/323118727352"}]
    with pytest.raises(ConsultaRechazada):
        tp.shopify_agregar_productos_a_coleccion("1", [str(i) for i in range(251)])
