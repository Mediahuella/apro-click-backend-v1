"""El rol MCP («Conector IA») no entra al panel, y el trigger CustomMessage arma los
correos de Cognito con la gráfica de Apro Click."""
from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from handlers import cognito_custom_message as trigger
from services import auth_service as mod


class _Resultado:
    def __init__(self, valor):
        self.valor = valor

    def scalar_one_or_none(self):
        return self.valor


def _sesion_con(valor):
    @contextmanager
    def fabrica():
        yield SimpleNamespace(execute=lambda *_a, **_k: _Resultado(valor))

    return fabrica


def _jwt(sub):
    cuerpo = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"x.{cuerpo}.y"


def _no_llamar(*_a, **_k):
    raise AssertionError("no debía llamar a Cognito")


def test_login_rechaza_mcp_antes_de_cognito(monkeypatch):
    usuario = SimpleNamespace(role="MCP", status="ACTIVE")
    monkeypatch.setattr(mod, "get_session", _sesion_con(usuario))
    monkeypatch.setattr(mod, "initiate_auth", _no_llamar)
    with pytest.raises(mod.SoloConectorError, match="conector IA"):
        mod.AuthService().login("ia@x.cl", "clave")


def test_login_admin_sigue_funcionando(monkeypatch):
    usuario = SimpleNamespace(role="ADMIN", status="ACTIVE")
    monkeypatch.setattr(mod, "get_session", _sesion_con(usuario))
    monkeypatch.setattr(mod, "initiate_auth", lambda *_: {"AuthenticationResult": {
        "AccessToken": "a", "IdToken": "i", "RefreshToken": "r", "ExpiresIn": 3600, "TokenType": "Bearer"}})
    assert mod.AuthService().login("admin@x.cl", "clave")["access_token"] == "a"


def test_refresh_rechaza_mcp(monkeypatch):
    monkeypatch.setattr(mod, "get_session", _sesion_con("MCP"))
    monkeypatch.setattr(mod, "refresh_auth", lambda *_: {"AuthenticationResult": {
        "AccessToken": _jwt("sub-1"), "IdToken": "i", "ExpiresIn": 3600, "TokenType": "Bearer"}})
    with pytest.raises(mod.SoloConectorError):
        mod.AuthService().refresh_session("rt")


def test_cambio_de_clave_rechaza_mcp(monkeypatch):
    monkeypatch.setattr(mod, "get_session", _sesion_con("MCP"))
    monkeypatch.setattr(mod, "respond_to_auth_challenge", _no_llamar)
    with pytest.raises(mod.SoloConectorError):
        mod.AuthService().change_first_time_password("ia@x.cl", "Clave1234", "ses")


def _evento(trigger_source, metadata=None):
    return {"triggerSource": trigger_source, "response": {},
            "request": {"userAttributes": {"given_name": "Ana", "email": "ana@x.cl"},
                        "clientMetadata": metadata or {}}}


@pytest.mark.parametrize("fuente,metadata,asunto,contiene,no_contiene", [
    ("CustomMessage_AdminCreateUser", {"role": "ADMIN"}, "panel", "aproclick.mediahuella.com/login", "Conector IA"),
    ("CustomMessage_AdminCreateUser", {"role": "MCP"}, "Conector IA", "/mcp", "aproclick.mediahuella.com/login"),
    ("CustomMessage_ForgotPassword", {}, "restablecer", "forgot-password/confirm?email=ana%40x.cl", "Conector IA"),
    ("CustomMessage_ForgotPassword", {"origen": "mcp"}, "restablecer", "Conector IA", "forgot-password"),
])
def test_trigger_correos(fuente, metadata, asunto, contiene, no_contiene):
    respuesta = trigger.lambda_handler(_evento(fuente, metadata), None)["response"]
    html = respuesta["emailMessage"]
    assert asunto in respuesta["emailSubject"]
    assert "{####}" in html and len(html) < 20_000
    assert contiene in html and no_contiene not in html
    if fuente.endswith("AdminCreateUser"):
        assert "{username}" in html


def test_trigger_otros_eventos_sin_cambios():
    evento = _evento("CustomMessage_ResendCode")
    assert trigger.lambda_handler(evento, None)["response"] == {}


def test_trigger_error_no_bloquea(monkeypatch):
    def falla(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(trigger, "cognito_invitacion", falla)
    assert trigger.lambda_handler(_evento("CustomMessage_AdminCreateUser"), None)["response"] == {}
