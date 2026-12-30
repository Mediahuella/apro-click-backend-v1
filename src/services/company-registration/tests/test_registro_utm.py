"""UTM de campaña guardadas con la solicitud de registro."""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from database.base import Base
import database.models  # noqa: F401  registra los modelos en Base
from database.models.registration_request import CompanyRegistrationRequest
from services import registration_request_service as svc_mod


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def crear(monkeypatch):
    """Crea una solicitud y devuelve (respuesta de la API, payload guardado)."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    @contextmanager
    def _get_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(svc_mod, "get_session", _get_session)
    monkeypatch.setattr(svc_mod, "encolar_nueva_solicitud", lambda **kw: None)

    def _crear(**extra):
        out = svc_mod.RegistrationRequestService().create_public_request(
            {
                "company_name": "CO STUDIO SPA",
                "rut": "76943201-9",
                "contact_name": "Ana Pérez",
                "contact_email": "ana@costudio.cl",
                **extra,
            }
        )
        with _get_session() as session:
            return out, session.query(CompanyRegistrationRequest).one().payload

    return _crear


def test_guarda_y_devuelve_las_utm(crear):
    out, payload = crear(utm_source=" google ", utm_campaign="registro-dic")

    assert payload["utm_source"] == out["utm_source"] == "google"
    assert payload["utm_campaign"] == out["utm_campaign"] == "registro-dic"
    assert "utm_medium" not in payload
    assert out["utm_medium"] is None


def test_utm_invalidas_no_impiden_el_registro(crear):
    _, payload = crear(utm_source=123, utm_medium="  ", utm_term="x" * 500)

    assert "utm_source" not in payload
    assert "utm_medium" not in payload
    assert payload["utm_term"] == "x" * svc_mod.UTM_MAX_LENGTH
