"""Tests de la orden de compra de pedidos con crédito."""
from __future__ import annotations

import io
import json
import uuid
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401
from database.models.company import Company
from handlers import quotes as quotes_handler
from services import purchase_order_service as svc
from services import s3_uploads

BASE = "/api/v1/quotes/purchase-orders"


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


class _S3Fake:
    contenido = b"%PDF-1.7 orden"

    def generate_presigned_post(self, *, Key, Fields, **_):
        return {"url": "https://s3", "fields": {**Fields, "key": Key}}

    def get_object(self, **_):
        return {"Body": io.BytesIO(self.contenido), "ContentRange": "bytes 0-13/14"}

    def generate_presigned_url(self, _op, *, Params, ExpiresIn):
        return f"https://s3/{Params['Key']}?firma"


@pytest.fixture(autouse=True)
def entorno(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(Company(id=uuid.uuid4(), name="A", shopify_company_id="100", payment_type="CREDIT"))
        s.add(Company(id=uuid.uuid4(), name="B", shopify_company_id="200", payment_type="DIRECT"))
        s.commit()

    @contextmanager
    def _get_session():
        with Session(engine) as session:
            yield session

    fake = _S3Fake()
    monkeypatch.setattr(svc, "get_session", _get_session)
    monkeypatch.setattr(s3_uploads, "s3", lambda: fake)
    monkeypatch.setenv("TRANSFER_RECEIPTS_BUCKET", "archivos")
    monkeypatch.setenv("QUOTES_PUBLIC_API_KEY", "clave")
    monkeypatch.setenv("QUOTES_PDF_LINK_SECRET", "secreto")
    monkeypatch.setenv("QUOTES_PUBLIC_BASE_URL", "https://api.test")
    return fake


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
    return resp


def _crear(empresa="gid://shopify/Company/100", tipo="application/pdf", **kw):
    return _http("POST", BASE, body={"shopify_company_id": empresa, "content_type": tipo}, **kw)


def test_flujo_completo_hasta_el_link():
    key = json.loads(_crear()["body"])["data"]["key"]
    assert key.startswith("oc/100/")
    r = _http("POST", f"{BASE}/confirm", body={"shopify_company_id": "100", "key": key})
    url = urlsplit(json.loads(r["body"])["data"]["file_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"https://api.test{BASE}/file"

    query = dict(parse_qsl(url.query))
    r = _http("GET", f"{BASE}/file", query=query, key="")
    assert r["statusCode"] == 302
    location = r.get("headers", {}).get("Location") or r["multiValueHeaders"]["Location"][0]
    assert location == f"https://s3/{key}?firma"
    otra = key.replace("oc/100", "oc/200")
    assert _http("GET", f"{BASE}/file", query={**query, "key": otra})["statusCode"] == 404
    assert _http("GET", f"{BASE}/file", query={"key": key, "token": "ñ"})["statusCode"] == 404


def test_exige_clave_credito_y_tipo():
    assert _crear(key="mala")["statusCode"] == 401
    assert _crear(empresa="200")["statusCode"] == 400
    assert _crear(empresa="999")["statusCode"] == 400
    for tipo in ("text/html", "image/jpeg", "image/png", ""):
        r = _crear(tipo=tipo)
        assert r["statusCode"] == 400 and "PDF" in r["body"]


def test_no_confirma_archivo_ajeno_ni_falso(entorno):
    key = json.loads(_crear()["body"])["data"]["key"]
    for empresa, k in (("200", key), ("100", "otro/archivo.pdf"), ("100", f"../{key}")):
        r = _http("POST", f"{BASE}/confirm", body={"shopify_company_id": empresa, "key": k})
        assert r["statusCode"] == 404
    # Una imagen renombrada a .pdf tampoco pasa: se mira el contenido.
    for contenido in (b"<html>", b"\x89PNG datos"):
        entorno.contenido = contenido
        r = _http("POST", f"{BASE}/confirm", body={"shopify_company_id": "100", "key": key})
        assert r["statusCode"] == 400
    entorno.contenido = b"\x89PNG datos"
    imagen = key.replace(".pdf", ".png")
    r = _http("POST", f"{BASE}/confirm", body={"shopify_company_id": "100", "key": imagen})
    assert r["statusCode"] == 400


def test_el_link_de_una_imagen_anterior_sigue_abriendo():
    key = f"oc/100/{uuid.uuid4()}.png"
    query = {"key": key, "token": svc.sign_purchase_order_token(key)}
    assert _http("GET", f"{BASE}/file", query=query, key="")["statusCode"] == 302
