"""Tests de los comprobantes de transferencia (``transfer_receipt_service``)."""
from __future__ import annotations

import io
import json
import uuid
from contextlib import contextmanager
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401
from database.models.company import Company
from database.models.shopify_order import ShopifyOrder
from database.models.transfer_receipt import TransferReceipt
from handlers import quotes as quotes_handler
from services import apro_ia_client, quote_service, s3_uploads
from services import transfer_receipt_service as svc


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


class _S3Fake:
    def __init__(self):
        self.objetos: dict[str, bytes] = {}

    def generate_presigned_post(self, *, Bucket, Key, Fields, Conditions, ExpiresIn):
        assert ["content-length-range", 1, s3_uploads.MAX_BYTES] in Conditions
        return {"url": f"https://{Bucket}.s3", "fields": {**Fields, "key": Key}}

    def get_object(self, *, Bucket, Key, Range=None):
        if Key not in self.objetos:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        data = self.objetos[Key]
        cuerpo = data[:16] if Range else data
        return {"Body": io.BytesIO(cuerpo), "ContentRange": f"bytes 0-15/{len(data)}"}


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(svc, "get_session", _get_session)
    monkeypatch.setattr(quote_service, "get_session", _get_session)
    monkeypatch.setattr(quote_service, "encolar_transferencia_estado", lambda **k: None)
    monkeypatch.setattr(
        quote_service.draft_order_service, "tag_order_payment_rejected", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        quote_service.draft_order_service, "mark_order_paid", lambda *a, **k: {}
    )
    monkeypatch.setenv("TRANSFER_RECEIPTS_BUCKET", "comprobantes")
    monkeypatch.setenv("QUOTES_PUBLIC_API_KEY", "clave")
    monkeypatch.delenv("APRO_IA_RECEIPTS_PATH", raising=False)
    return _get_session


@pytest.fixture()
def s3(monkeypatch):
    fake = _S3Fake()
    monkeypatch.setattr(s3_uploads, "s3", lambda: fake)
    return fake


@pytest.fixture()
def pedido(db):
    """Pedido #1013 pendiente con transferencia de la empresa 100."""
    with db() as s:
        for numero, rut in (("100", "76486379-8"), ("200", "76217505-3")):
            s.add(Company(id=uuid.uuid4(), name=f"E{numero}", shopify_company_id=numero, billing_rut=rut))
        s.flush()
        empresa = s.scalar(select(Company).where(Company.shopify_company_id == "100"))

        def crear(numero, estado, medio):
            o = ShopifyOrder(
                id=uuid.uuid4(), shopify_order_id=f"67233096{numero}", shop_domain="t",
                company_id=empresa.id, order_name=f"#{numero}", financial_status=estado,
                payment_gateway_names=[medio], total_price=Decimal("11900"),
            )
            s.add(o)
            return str(o.id)

        principal = crear(1013, "pending", "Bank Deposit")
        crear(1014, "paid", "Bank Deposit")
        crear(1015, "pending", "Transbank Webpay")
        s.commit()
    return principal


def _subir(s3, pedido, contenido=b"%PDF-1.7 datos del pago", nombre="pago.pdf"):
    alta = svc.create_upload(
        "100", {"order_id": pedido, "file_name": nombre, "content_type": "application/pdf"}
    )
    s3.objetos[alta["upload"]["fields"]["key"]] = contenido
    return alta["id"]


def _estado(db, receipt_id):
    with db() as s:
        return s.get(TransferReceipt, uuid.UUID(receipt_id))


def _webhook(status, folio):
    return quote_service.handle_apro_ia_transfer_webhook(
        {"folio": folio, "rut": "764863798", "status": status, "order": "1013"}
    )


def test_lista_solo_transferencias_pendientes_de_la_empresa(pedido, s3):
    items = svc.list_pending_orders("100")["items"]
    assert [i["order_name"] for i in items] == ["#1013"]
    assert items[0]["receipt"] is None
    assert svc.list_pending_orders("200")["items"] == []


def test_subida_completa_queda_recibida_y_pendiente_de_envio(db, pedido, s3):
    rid = _subir(s3, pedido)
    # Sin confirmar no se muestra.
    assert svc.list_pending_orders("100")["items"][0]["receipt"] is None
    assert svc.confirm_upload("100", rid)["status"] == "RECIBIDO"
    guardado = _estado(db, rid)
    assert guardado.size_bytes == len(b"%PDF-1.7 datos del pago")
    assert guardado.apro_ia_sent_at is None and guardado.apro_ia_error is None
    assert svc.list_pending_orders("100")["items"][0]["receipt"]["file_name"] == "pago.pdf"


def test_otra_empresa_no_puede_subir_ni_confirmar(pedido, s3):
    with pytest.raises(svc.ReceiptNotFoundError):
        svc.create_upload("200", {"order_id": pedido, "content_type": "application/pdf"})
    rid = _subir(s3, pedido)
    with pytest.raises(svc.ReceiptNotFoundError):
        svc.confirm_upload("200", rid)


def test_rechaza_tipo_no_admitido_contenido_falso_y_archivo_ausente(pedido, s3):
    with pytest.raises(ValueError, match="PDF, JPG o PNG"):
        svc.create_upload("100", {"order_id": pedido, "content_type": "text/html"})
    with pytest.raises(ValueError, match="válido"):
        svc.confirm_upload("100", _subir(s3, pedido, b"<html>"))
    alta = svc.create_upload("100", {"order_id": pedido, "content_type": "image/png"})
    with pytest.raises(ValueError, match="aún no se ha subido"):
        svc.confirm_upload("100", alta["id"])


def test_tope_de_subidas_por_pedido(pedido, s3):
    for _ in range(svc.MAX_UPLOADS_PER_ORDER):
        _subir(s3, pedido)
    with pytest.raises(ValueError, match="máximo"):
        _subir(s3, pedido)


def test_nombre_de_archivo_saneado():
    assert s3_uploads.clean_file_name('C:\\fakepath\\pa"go\r\n.pdf', "x") == "pago.pdf"
    assert s3_uploads.clean_file_name(None, "comprobante") == "comprobante"


def test_envio_habilitado_marca_enviado_y_no_repite(db, pedido, s3, monkeypatch):
    enviados = []
    monkeypatch.setenv("APRO_IA_RECEIPTS_PATH", "/comprobantes")
    monkeypatch.setattr(apro_ia_client, "enviar_comprobante", lambda **k: enviados.append(k))
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    svc.confirm_upload("100", rid)
    assert len(enviados) == 1
    assert enviados[0]["order"] == "1013" and enviados[0]["amount"] == "11900"
    assert enviados[0]["contenido"].startswith(b"%PDF")
    assert _estado(db, rid).apro_ia_sent_at is not None


def test_si_apro_ia_falla_el_cliente_no_se_entera_y_queda_pendiente(db, pedido, s3, monkeypatch):
    def falla(**_):
        raise RuntimeError("HTTP 500")

    monkeypatch.setenv("APRO_IA_RECEIPTS_PATH", "/comprobantes")
    monkeypatch.setattr(apro_ia_client, "enviar_comprobante", falla)
    rid = _subir(s3, pedido)
    assert svc.confirm_upload("100", rid)["status"] == "RECIBIDO"
    assert _estado(db, rid).apro_ia_error == "HTTP 500"
    with db() as s:
        assert svc.pending_receipt_ids(s) == [rid]


def test_multipart_de_apro_ia(monkeypatch):
    llamada = {}
    monkeypatch.setenv("APRO_IA_RECEIPTS_PATH", "/comprobantes")
    monkeypatch.setattr(
        apro_ia_client,
        "_enviar",
        lambda metodo, path, data, ct, **k: llamada.update(path=path, data=data, ct=ct),
    )
    apro_ia_client.enviar_comprobante(
        contenido=b"%PDF\r\n\x00", file_name="p.pdf", content_type="application/pdf",
        order="1013", rut="76486379-8", amount="11900", receipt_id="abc",
    )
    from email import message_from_bytes

    msg = message_from_bytes(b"Content-Type: " + llamada["ct"].encode() + b"\r\n\r\n" + llamada["data"])
    partes = {p.get_param("name", header="content-disposition"): p for p in msg.get_payload()}
    assert partes["order"].get_payload() == "1013"
    assert partes["file"].get_filename() == "p.pdf"
    assert b"%PDF\r\n\x00\r\n--" in llamada["data"]


def test_webhook_resuelve_el_comprobante(db, pedido, s3):
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    _webhook("Descartada", "T-1")
    assert _estado(db, rid).status == "RECHAZADO"

    # El cliente sube otro; el reenvío del rechazo anterior no lo toca.
    nuevo = _subir(s3, pedido)
    svc.confirm_upload("100", nuevo)
    _webhook("Descartada", "T-1")
    assert _estado(db, nuevo).status == "RECIBIDO"
    _webhook("Aprobada", "T-2")
    assert _estado(db, nuevo).status == "APROBADO"
    assert _estado(db, rid).status == "RECHAZADO"


def _http(metodo, ruta, *, body=None, query=None, key="clave"):
    resp = quotes_handler.lambda_handler(
        {
            "version": "2.0", "routeKey": "$default", "rawPath": ruta, "rawQueryString": "",
            "headers": {"x-api-key": key, "content-type": "application/json"},
            "queryStringParameters": query or {},
            "requestContext": {"http": {"method": metodo, "path": ruta}, "stage": "$default"},
            "body": json.dumps(body) if body is not None else None,
            "isBase64Encoded": False,
        },
        None,
    )
    return resp["statusCode"], json.loads(resp["body"])


def test_endpoints(pedido, s3):
    base = "/api/v1/quotes/transfer-receipts"
    empresa = {"shopify_company_id": "100"}
    assert _http("GET", base, query=empresa, key="mala")[0] == 401
    assert _http("GET", base)[0] == 400
    codigo, r = _http("GET", base, query=empresa)
    assert codigo == 200 and len(r["data"]["items"]) == 1

    codigo, r = _http("POST", base, body={
        **empresa, "order_id": pedido, "file_name": "a.pdf", "content_type": "application/pdf"})
    assert codigo == 200
    s3.objetos[r["data"]["upload"]["fields"]["key"]] = b"%PDF-1"
    codigo, r = _http("POST", f"{base}/{r['data']['id']}/confirm", body=empresa)
    assert codigo == 200 and r["data"]["status"] == "RECIBIDO"
    assert _http("POST", f"{base}/no-es-uuid/confirm", body=empresa)[0] == 404
