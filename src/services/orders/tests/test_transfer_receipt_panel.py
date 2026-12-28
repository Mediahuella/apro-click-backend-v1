"""El listado y el detalle de pedidos exponen el comprobante de transferencia."""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

import database.models  # noqa: F401
from database.base import Base
from database.models.shopify_order import ShopifyOrder
from database.models.transfer_receipt import TransferReceipt
from services import order_service


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


def test_comprobante_vigente_en_listado_y_detalle(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(order_service, "get_session", _get_session)
    monkeypatch.setenv("QUOTES_PDF_LINK_SECRET", "secreto")
    monkeypatch.setenv("QUOTES_PUBLIC_BASE_URL", "https://api.test")
    ahora = datetime.now(timezone.utc)
    con, sin, vigente = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with _get_session() as s:
        for oid, numero in ((con, "1"), (sin, "2")):
            s.add(ShopifyOrder(
                id=oid, shopify_order_id=numero, shop_domain="t", order_name=f"#{numero}",
                shipping_address={},
            ))
        s.flush()
        for rid, estado, hace in (
            (uuid.uuid4(), "RECHAZADO", 2), (vigente, "RECIBIDO", 1), (uuid.uuid4(), "SUBIENDO", 0),
        ):
            s.add(TransferReceipt(
                id=rid, order_id=con, status=estado, file_name="a.pdf",
                content_type="application/pdf", s3_bucket="b", s3_key="k",
                uploaded_at=ahora - timedelta(hours=hace) if hace else None,
            ))
        s.commit()

    admin = {"role": "ADMIN"}
    filas = order_service.list_orders_for_user(
        admin, limit=10, offset=0, status=None, company_id=None
    )
    por_id = {f["id"]: f["transfer_receipt"] for f in filas}
    assert por_id[str(sin)] is None
    assert (por_id[str(con)]["id"], por_id[str(con)]["status"]) == (str(vigente), "RECIBIDO")
    assert por_id[str(con)]["file_url"].startswith(
        f"https://api.test/api/v1/quotes/transfer-receipts/{vigente}/file?token="
    )
    detalle = order_service.get_order_for_user(admin, str(con))
    assert detalle["transfer_receipt"] == por_id[str(con)]
