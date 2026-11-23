"""OC de facturas: cotizaciones + compras directas del checkout."""
from __future__ import annotations

from datetime import datetime, timezone

from services.quote_lookup import combinar_ocs, oc_de_pedido


def _t(dia: int) -> datetime:
    return datetime(2026, 11, dia, tzinfo=timezone.utc)


def test_oc_de_pedido_sin_ceros_ni_almohadilla():
    assert oc_de_pedido("#1155") == "AC-1155"
    assert oc_de_pedido("1155") == "AC-1155"
    assert oc_de_pedido("#0042") == "AC-42"


def test_oc_de_pedido_sin_numero():
    assert oc_de_pedido("") is None
    assert oc_de_pedido(None) is None


def test_combinar_ordena_por_fecha_y_corta():
    cot = [(_t(1), {"quote_folio": "AC-000358", "oc_folio": "AC-000358", "order_name": None})]
    ped = [
        (_t(11), {"quote_folio": None, "oc_folio": "AC-1155", "order_name": "#1155"}),
        (_t(5), {"quote_folio": None, "oc_folio": "AC-1126", "order_name": "#1126"}),
    ]
    out = combinar_ocs(cot, ped, limit=2)
    assert [o["oc_folio"] for o in out] == ["AC-1155", "AC-1126"]


def test_combinar_descarta_repetidas_y_vacias():
    cot = [(_t(3), {"quote_folio": "X", "oc_folio": "AC-1", "order_name": None})]
    ped = [
        (_t(2), {"quote_folio": None, "oc_folio": "AC-1", "order_name": "#1"}),
        (_t(1), {"quote_folio": None, "oc_folio": None, "order_name": "raro"}),
    ]
    out = combinar_ocs(cot, ped, limit=10)
    assert out == [{"quote_folio": "X", "oc_folio": "AC-1", "order_name": None}]


def test_normalizar_facturas_lista_y_objeto():
    from services.dms_invoices_client import normalizar_facturas

    f = {"folio": "3797372", "date": "20261112", "invoiceUrl": "u", "receptionUrl": ""}
    assert normalizar_facturas([f, f]) == [f, f]
    assert normalizar_facturas(f) == [f]
    assert normalizar_facturas([{"folio": "sin url"}]) == []
    assert normalizar_facturas(None) == []
