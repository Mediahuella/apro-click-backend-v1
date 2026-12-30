"""Tests de los comprobantes de transferencia (``transfer_receipt_service``)."""
from __future__ import annotations

import io
import json
import re
import uuid
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401
from database.models.company import Company
from database.models.quote_request import QuoteRequest
from database.models.shopify_order import ShopifyOrder
from database.models.transfer_receipt import TransferReceipt
from database.models.user import User
from database.models.user_company import UserCompany
from handlers import quotes as quotes_handler
from handlers import transfer_receipts as sender
from services import apro_ia_client, quote_service, quote_timeline_service, s3_uploads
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

    def generate_presigned_url(self, operacion, *, Params, ExpiresIn):
        return f"https://{Params['Bucket']}.s3/{Params['Key']}"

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
    monkeypatch.setattr(svc, "encolar_comprobante_transferencia", lambda **k: None)
    # El envío en segundo plano corre aquí mismo.
    monkeypatch.setattr(svc, "enqueue_send", svc.send_to_apro_ia)
    monkeypatch.setenv("TRANSFER_RECEIPTS_BUCKET", "comprobantes")
    monkeypatch.setenv("QUOTES_PUBLIC_API_KEY", "clave")
    for var in ("APRO_IA_RECEIPTS_ENV", "APRO_IA_RECEIPTS_URL", "APRO_IA_RECEIPTS_URL_QA"):
        monkeypatch.delenv(var, raising=False)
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


@pytest.fixture()
def envio_qa(monkeypatch):
    enviados = []
    monkeypatch.setenv("APRO_IA_RECEIPTS_URL_QA", "https://qa.test/proof")
    monkeypatch.setenv("APRO_IA_QA_ALLOWED_RUTS", "76.486.379-8")
    monkeypatch.setenv("QUOTES_PUBLIC_BASE_URL", "https://api.test")
    monkeypatch.setenv("QUOTES_PDF_LINK_SECRET", "secreto")
    monkeypatch.setattr(apro_ia_client, "enviar_comprobante", lambda **k: enviados.append(k))
    return enviados


def test_envio_habilitado_marca_enviado_y_no_repite(db, pedido, s3, envio_qa):
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    svc.confirm_upload("100", rid)
    assert len(envio_qa) == 1
    enviado = envio_qa[0]
    assert set(enviado) == {"order", "url_file", "timestamp"}
    assert enviado["order"] == "AC#1013"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", enviado["timestamp"])
    assert _estado(db, rid).apro_ia_sent_at is not None

    # El link que recibe APRO IA abre el archivo sin sesión ni API key.
    link = urlsplit(enviado["url_file"])
    assert link.netloc == "api.test"
    codigo, resp = _http_crudo("GET", link.path, query=dict(parse_qsl(link.query)), key="")
    assert codigo == 302
    location = (resp.get("headers") or {}).get("Location") or resp["multiValueHeaders"]["Location"][0]
    assert location.endswith(f"{pedido}/{rid}.pdf")
    assert _http_crudo("GET", link.path, query={"token": "malo"}, key="")[0] == 404
    assert _http_crudo("GET", link.path, key="")[0] == 404


def test_en_qa_un_cliente_real_queda_pendiente_para_produccion(
    db, pedido, s3, envio_qa, monkeypatch
):
    monkeypatch.setenv("APRO_IA_QA_ALLOWED_RUTS", "11111111-1")
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    assert envio_qa == [] and _estado(db, rid).apro_ia_sent_at is None
    with db() as s:
        assert svc.pending_receipt_ids(s) == []

    # Con prod elegido pero sin URL, sigue apagado; con URL, se envía.
    monkeypatch.setenv("APRO_IA_RECEIPTS_ENV", "prod")
    assert svc.send_to_apro_ia(rid) is False
    monkeypatch.setenv("APRO_IA_RECEIPTS_URL", "https://prod.test/proof")
    with db() as s:
        assert svc.pending_receipt_ids(s) == [rid]
    assert svc.send_to_apro_ia(rid) is True


def test_si_apro_ia_falla_el_cliente_no_se_entera_y_queda_pendiente(
    db, pedido, s3, envio_qa, monkeypatch
):
    def falla(**_):
        raise RuntimeError("HTTP 500")

    monkeypatch.setattr(apro_ia_client, "enviar_comprobante", falla)
    rid = _subir(s3, pedido)
    assert svc.confirm_upload("100", rid)["status"] == "RECIBIDO"
    assert _estado(db, rid).apro_ia_error == "HTTP 500"
    with db() as s:
        assert svc.pending_receipt_ids(s) == [rid]


def test_el_envio_se_encarga_a_otra_lambda_sin_esperar(monkeypatch):
    llamadas = []

    class _Lambda:
        def invoke(self, **k):
            llamadas.append(k)

    monkeypatch.setenv("TRANSFER_RECEIPT_SENDER_FUNCTION", "envio")
    monkeypatch.setattr(svc.boto3, "client", lambda nombre: _Lambda())
    svc.enqueue_send("abc")
    assert llamadas[0]["FunctionName"] == "envio"
    assert llamadas[0]["InvocationType"] == "Event"
    assert json.loads(llamadas[0]["Payload"]) == {"receipt_id": "abc"}


def test_si_no_se_puede_encargar_el_envio_queda_pendiente(
    db, pedido, s3, envio_qa, monkeypatch
):
    def falla(_):
        raise RuntimeError("sin permiso")

    monkeypatch.setattr(svc, "enqueue_send", falla)
    rid = _subir(s3, pedido)
    assert svc.confirm_upload("100", rid)["status"] == "RECIBIDO"
    with db() as s:
        assert svc.pending_receipt_ids(s) == [rid]


def test_la_lambda_de_envio_marca_el_comprobante(db, pedido, s3, envio_qa, monkeypatch):
    monkeypatch.setattr(svc, "enqueue_send", lambda _: None)
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    assert envio_qa == []
    contexto = SimpleNamespace(
        function_name="envio", memory_limit_in_mb=512,
        invoked_function_arn="arn", aws_request_id="1",
    )
    assert sender.lambda_handler({"receipt_id": rid}, contexto) == {"enviado": True}
    assert _estado(db, rid).apro_ia_sent_at is not None


def test_peticion_a_apro_ia(monkeypatch):
    peticiones = []

    class _Resp(io.BytesIO):
        status = 200

    def _urlopen(req, timeout):
        peticiones.append(req)
        return _Resp(b"ok")

    monkeypatch.delenv("APRO_IA_RECEIPTS_ENV", raising=False)
    monkeypatch.setenv("APRO_IA_RECEIPTS_URL_QA", "https://qa.test/proof")
    monkeypatch.setenv("APRO_IA_BEARER_TOKEN_QA", "token-qa")
    monkeypatch.setattr(apro_ia_client.urllib.request, "urlopen", _urlopen)
    datos = {"order": "AC#1013", "url_file": "https://a/b", "timestamp": "2026-12-28T12:00:00Z"}
    apro_ia_client.enviar_comprobante(**datos)
    req = peticiones[0]
    assert (req.get_method(), req.full_url) == ("POST", "https://qa.test/proof")
    assert json.loads(req.data) == datos
    assert req.get_header("Authorization") == "Bearer token-qa"


def test_avisa_una_vez_al_vendedor_de_cartera_y_a_los_admin(db, pedido, s3, monkeypatch):
    avisos = []
    monkeypatch.setattr(svc, "encolar_comprobante_transferencia", lambda **k: avisos.append(k))
    with db() as s:
        def usuario(email, rol, estado="ACTIVE"):
            u = User(
                id=uuid.uuid4(), cognito_sub=email, email=email, role=rol, status=estado,
                given_name="N", family_name="A",
            )
            s.add(u)
            return u

        vendedor = usuario("vendedor@x.cl", "SALES")
        usuario("otro@x.cl", "SALES")
        usuario("admin@x.cl", "ADMIN")
        usuario("inactivo@x.cl", "ADMIN", "DISABLED")
        s.flush()
        empresa = s.scalar(select(Company).where(Company.shopify_company_id == "100"))
        s.add(UserCompany(user_id=vendedor.id, company_id=empresa.id))
        s.commit()
    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    svc.confirm_upload("100", rid)
    assert avisos == [{
        "staff_emails": ["vendedor@x.cl", "admin@x.cl"], "company_name": "E100",
        "order_name": "#1013", "order_id": pedido, "file_name": "pago.pdf", "total": "$11.900",
        "uploaded_by": None,
    }]


def test_si_falla_el_aviso_igual_se_guarda_y_se_envia(db, pedido, s3, envio_qa, monkeypatch):
    def falla(*_):
        raise RuntimeError("SQS")

    monkeypatch.setattr(svc, "_avisar_equipo", falla)
    rid = _subir(s3, pedido)
    assert svc.confirm_upload("100", rid)["status"] == "RECIBIDO"
    assert len(envio_qa) == 1


def test_panel_ve_el_comprobante_en_la_cotizacion_y_el_cliente_no(
    db, pedido, s3, envio_qa, monkeypatch
):
    monkeypatch.setattr(quote_service, "sync_completed_drafts", lambda *a: {})
    monkeypatch.setattr(quote_service, "_estado_edicion_pedido", lambda *a: None)
    monkeypatch.setattr(quote_timeline_service, "get_session", db)
    with db() as s:
        empresa = s.scalar(select(Company).where(Company.shopify_company_id == "100"))
        quote = QuoteRequest(
            id=uuid.uuid4(), company_id=empresa.id, shopify_company_id="100",
            shop_domain="t", status="ACEPTADA", order_gid="gid://shopify/Order/672330961013",
        )
        s.add(quote)
        s.commit()
        qid = str(quote.id)
    admin = {"id": str(uuid.uuid4()), "role": "ADMIN"}
    assert quote_service.get_quote(qid, user=admin)["order"]["transfer_receipt"] is None

    rid = _subir(s3, pedido)
    svc.confirm_upload("100", rid)
    visto = quote_service.get_quote(qid, user=admin)["order"]["transfer_receipt"]
    assert (visto["id"], visto["status"]) == (rid, "RECIBIDO")
    assert visto["apro_ia_sent_at"] and visto["file_url"] == envio_qa[0]["url_file"]
    listado = quote_service.list_quotes(user=admin)["items"][0]
    assert listado["order"]["transfer_receipt"] == visto
    cliente = quote_service.get_quote(qid, shopify_company_id="100")
    assert "transfer_receipt" not in cliente["order"]

    hitos = quote_timeline_service.list_timeline(qid, user=admin)["items"]
    subidos = [h for h in hitos if h["event_type"] == "transfer_receipt_uploaded"]
    assert [h["metadata"]["file_name"] for h in subidos] == ["pago.pdf"]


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


def _http_crudo(metodo, ruta, *, body=None, query=None, key="clave"):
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
    return resp["statusCode"], resp


def _http(metodo, ruta, **kw):
    codigo, resp = _http_crudo(metodo, ruta, **kw)
    return codigo, json.loads(resp["body"])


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


def _usuario(db, email, rol="SALES", empresas=()):
    with db() as s:
        u = User(
            id=uuid.uuid4(), cognito_sub=email, email=email, role=rol, status="ACTIVE",
            given_name="Ana", family_name="Soto",
        )
        s.add(u)
        s.flush()
        ids = [
            str(s.scalar(select(Company.id).where(Company.shopify_company_id == n)))
            for n in empresas
        ]
        for i in ids:
            s.add(UserCompany(user_id=u.id, company_id=uuid.UUID(i)))
        s.commit()
        return {
            "id": str(u.id), "email": email, "role": rol, "given_name": "Ana",
            "family_name": "Soto", "order_company_ids": ids,
        }


def _subir_panel(s3, user, pedido):
    alta = svc.create_upload_panel(
        user, {"order_id": pedido, "file_name": "pago.pdf", "content_type": "application/pdf"}
    )
    s3.objetos[alta["upload"]["fields"]["key"]] = b"%PDF-1.7 datos del pago"
    return alta["id"]


def test_el_vendedor_sube_el_comprobante_de_su_cartera(db, pedido, s3, envio_qa, monkeypatch):
    avisos = []
    monkeypatch.setattr(svc, "encolar_comprobante_transferencia", lambda **k: avisos.append(k))
    vendedor = _usuario(db, "v@x.cl", empresas=["100"])
    _usuario(db, "admin@x.cl", "ADMIN")
    assert [o["order_name"] for o in svc.list_pending_orders_panel(vendedor)["items"]] == ["#1013"]

    rid = _subir_panel(s3, vendedor, pedido)
    assert svc.confirm_upload_panel(vendedor, rid)["status"] == "RECIBIDO"
    item = svc.list_pending_orders_panel(vendedor)["items"][0]
    assert item["company_name"] == "E100"
    assert item["transfer_receipt"]["uploaded_by_name"] == "Ana Soto"
    assert len(envio_qa) == 1
    # Quien lo subió no recibe el aviso.
    assert [(a["staff_emails"], a["uploaded_by"]) for a in avisos] == [(["admin@x.cl"], "Ana Soto")]
    # El cliente ve que ya hay comprobante, sin saber quién lo subió.
    visto = svc.list_pending_orders("100")["items"][0]["receipt"]
    assert visto["id"] == rid and "uploaded_by_name" not in visto


def test_el_panel_respeta_la_cartera_y_al_autor(db, pedido, s3):
    ajeno = _usuario(db, "ajeno@x.cl", empresas=["200"])
    sin_cartera = _usuario(db, "nuevo@x.cl")
    admin = _usuario(db, "admin@x.cl", "ADMIN")
    for user in (ajeno, sin_cartera):
        assert svc.list_pending_orders_panel(user)["items"] == []
        with pytest.raises(svc.ReceiptNotFoundError):
            _subir_panel(s3, user, pedido)
    del_cliente = _subir(s3, pedido)
    with pytest.raises(svc.ReceiptNotFoundError):
        svc.confirm_upload_panel(admin, del_cliente)
    propio = _subir_panel(s3, admin, pedido)
    assert svc.confirm_upload_panel(admin, propio)["status"] == "RECIBIDO"


def test_panel_solo_pedidos_pendientes_con_transferencia(db, pedido, s3):
    admin = _usuario(db, "admin@x.cl", "ADMIN")
    with db() as s:
        otros = [
            str(i) for i in s.scalars(
                select(ShopifyOrder.id).where(ShopifyOrder.order_name.in_(["#1014", "#1015"]))
            )
        ]
    assert len(otros) == 2
    for otro in otros:
        with pytest.raises(svc.ReceiptNotFoundError):
            _subir_panel(s3, admin, otro)


def test_rutas_del_panel_exigen_sesion_y_rol(db, pedido, s3, monkeypatch):
    ruta = "/api/v1/quotes/transfer-receipts/panel"
    assert _http("GET", ruta)[0] == 401  # la clave pública no basta
    usuario = _usuario(db, "v@x.cl", empresas=["100"])
    monkeypatch.setattr(quotes_handler, "_cognito_user_or_none", lambda: usuario)
    codigo, resp = _http("GET", ruta)
    assert codigo == 200 and len(resp["data"]["items"]) == 1
    codigo, resp = _http(
        "POST", ruta,
        body={"order_id": pedido, "file_name": "a.pdf", "content_type": "application/pdf"},
    )
    assert codigo == 200
    s3.objetos[resp["data"]["upload"]["fields"]["key"]] = b"%PDF-1.7 datos del pago"
    assert _http("POST", f"{ruta}/{resp['data']['id']}/confirm")[0] == 200
    monkeypatch.setattr(
        quotes_handler, "_cognito_user_or_none", lambda: {**usuario, "role": "KPI_VISUALIZERS"}
    )
    assert _http("GET", ruta)[0] == 403


def test_el_equipo_sube_a_pedidos_manual_y_el_cliente_no(db, pedido, s3):
    """#1215: el pedido creado desde una cotización queda con pago «manual»."""
    admin = _usuario(db, "admin@x.cl", "ADMIN")
    with db() as s:
        o = s.scalar(select(ShopifyOrder).where(ShopifyOrder.order_name == "#1015"))
        o.payment_gateway_names = ["manual"]
        manual = str(o.id)
        s.commit()
    listado = {o["order_name"] for o in svc.list_pending_orders_panel(admin)["items"]}
    assert listado == {"#1013", "#1015"}
    rid = _subir_panel(s3, admin, manual)
    assert svc.confirm_upload_panel(admin, rid)["status"] == "RECIBIDO"
    assert [o["order_name"] for o in svc.list_pending_orders("100")["items"]] == ["#1013"]
    with pytest.raises(svc.ReceiptNotFoundError):
        _subir(s3, manual)
