"""Filtros de solo lectura de consultar_sql y shopify_graphql."""
from __future__ import annotations

import pytest

from services.tools import ConsultaRechazada, es_graphql_solo_lectura, validar_sql_lectura


@pytest.mark.parametrize("sql", [
    "SELECT * FROM companies",
    "select count(*) from shopify_orders;",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT shopify_updated_at, comment FROM quote_requests",
    "SELECT 'delete; drop table x' AS texto",
    "SELECT jsonb_set('{}'::jsonb, '{a}', '1')",
    "-- comentario con update\nSELECT 1",
])
def test_acepta_lecturas(sql):
    assert validar_sql_lectura(sql)


@pytest.mark.parametrize("sql", [
    "UPDATE companies SET name = 'x'",
    "DELETE FROM clients",
    "SELECT 1; DELETE FROM clients",
    "COMMIT; SET default_transaction_read_only = off",
    "SET TRANSACTION READ WRITE",
    "WITH x AS (DELETE FROM clients RETURNING *) SELECT * FROM x",
    "EXPLAIN ANALYZE DELETE FROM clients",
    "SELECT * INTO copia FROM companies",
    "CREATE TABLE x (id int)",
    "",
    "   ;  ",
])
def test_rechaza_escrituras(sql):
    with pytest.raises(ConsultaRechazada):
        validar_sql_lectura(sql)


def test_graphql():
    assert es_graphql_solo_lectura("{ shop { name } }")
    assert es_graphql_solo_lectura('query { products(query: "title:mutation") { nodes { id } } }')
    assert not es_graphql_solo_lectura("mutation { productDelete(input: {id: \"x\"}) { userErrors { message } } }")
    assert not es_graphql_solo_lectura("# comentario\n  mutation M { x }")
    assert not es_graphql_solo_lectura("subscription { x }")
