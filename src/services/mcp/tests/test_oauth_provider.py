"""Flujo OAuth del conector: registro → authorize → login → token → refresh, y el
login con rol MCP, clave temporal y restablecimiento de clave."""
from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import anyio
import pytest
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from services.oauth_provider import AproClickOAuthProvider, SolicitudInvalida
from services.oauth_store import MemoryStore
from services.usuarios import DesafioClaveNueva, LoginRechazado, ServicioUsuarios, Usuario


def _usuarios_base():
    return {
        "sub-admin": {"id": "u-admin", "email": "admin@x.cl", "given_name": "Ana", "family_name": "A",
                      "role": "ADMIN", "status": "ACTIVE"},
        "sub-mcp": {"id": "u-mcp", "email": "ia@x.cl", "given_name": "Ia", "family_name": "I",
                    "role": "MCP", "status": "PENDING"},
        "sub-sales": {"id": "u-sales", "email": "ventas@x.cl", "given_name": "Beto", "family_name": "B",
                      "role": "SALES", "status": "ACTIVE"},
        "sub-off": {"id": "u-off", "email": "off@x.cl", "given_name": "C", "family_name": "C",
                    "role": "SUPERADMIN", "status": "DISABLED"},
    }


class _ErrorCognito(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


def _jwt(sub):
    cuerpo = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"x.{cuerpo}.y"


class CognitoFalso:
    """Claves: «ok» para todos; el usuario MCP tiene clave temporal «temp»."""

    def __init__(self, usuarios):
        self.usuarios = usuarios
        self.temporales = {"ia@x.cl": "temp"}
        self.codigos = {}
        self.metadata_olvido = None

    def _sub(self, email):
        return next((s for s, f in self.usuarios.items() if f["email"] == email), None)

    def iniciar(self, email, clave):
        sub = self._sub(email)
        if sub is None:
            raise _ErrorCognito("NotAuthorizedException")
        if email in self.temporales:
            if clave != self.temporales[email]:
                raise _ErrorCognito("NotAuthorizedException")
            return {"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": f"ses-{email}"}
        if clave != "ok":
            raise _ErrorCognito("NotAuthorizedException")
        return {"AuthenticationResult": {"IdToken": _jwt(sub)}}

    def clave_nueva(self, email, session, clave):
        if session != f"ses-{email}":
            raise _ErrorCognito("NotAuthorizedException")
        if len(clave) < 8:
            raise _ErrorCognito("InvalidPasswordException")
        self.temporales.pop(email, None)
        return {"AuthenticationResult": {"IdToken": _jwt(self._sub(email))}}

    def olvide_clave(self, email):
        self.metadata_olvido = {"origen": "mcp"}
        self.codigos[email] = "123456"

    def confirmar_olvido(self, email, codigo, clave):
        if self.codigos.get(email) != codigo:
            raise _ErrorCognito("CodeMismatchException")


class BdFalsa:
    def __init__(self, usuarios):
        self.usuarios = usuarios
        self.activados = []

    def buscar(self, columna, valor):
        for sub, fila in self.usuarios.items():
            if ((columna == "cognito_sub" and sub == valor) or (columna == "id" and fila["id"] == valor)
                    or (columna == "email" and fila["email"] == valor)):
                return dict(fila)
        return None

    def activar(self, user_id):
        self.activados.append(user_id)
        for fila in self.usuarios.values():
            if fila["id"] == user_id and fila["status"] == "PENDING":
                fila["status"] = "ACTIVE"


@pytest.fixture
def entorno():
    usuarios = _usuarios_base()
    cognito, bd = CognitoFalso(usuarios), BdFalsa(usuarios)
    provider = AproClickOAuthProvider(MemoryStore(), ServicioUsuarios(cognito, bd), "https://mcp.test")
    return provider, cognito, bd, usuarios


def _cliente():
    return OAuthClientInformationFull(client_id="cli-1", client_name="Claude",
                                      redirect_uris=["http://localhost:3333/callback"])


def _params(verifier="v" * 50):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return AuthorizationParams(state="st", scopes=[], code_challenge=challenge,
                               redirect_uri="http://localhost:3333/callback",
                               redirect_uri_provided_explicitly=True)


def _correr(coro):
    return anyio.run(lambda: coro)


def _tokens_para(provider, usuario):
    cliente = _cliente()
    _correr(provider.register_client(cliente))
    url = _correr(provider.authorize(cliente, _params()))
    destino = provider.completar_login(parse_qs(urlparse(url).query)["req"][0], usuario)
    codigo = _correr(provider.load_authorization_code(cliente, parse_qs(urlparse(destino).query)["code"][0]))
    return cliente, _correr(provider.exchange_authorization_code(cliente, codigo))


def test_flujo_completo(entorno):
    provider = entorno[0]
    cliente = _cliente()
    _correr(provider.register_client(cliente))
    assert _correr(provider.get_client("cli-1")).client_name == "Claude"

    url = _correr(provider.authorize(cliente, _params()))
    solicitud = parse_qs(urlparse(url).query)["req"][0]
    assert url.startswith("https://mcp.test/login?req=")

    usuario = provider.usuarios.autenticar("ADMIN@x.cl ", "ok")
    destino = provider.completar_login(solicitud, usuario)
    q = parse_qs(urlparse(destino).query)
    assert destino.startswith("http://localhost:3333/callback") and q["state"] == ["st"]

    codigo = _correr(provider.load_authorization_code(cliente, q["code"][0]))
    assert codigo.subject == "u-admin"
    tokens = _correr(provider.exchange_authorization_code(cliente, codigo))
    with pytest.raises(TokenError):  # el código es de un solo uso
        _correr(provider.exchange_authorization_code(cliente, codigo))
    with pytest.raises(SolicitudInvalida):  # la solicitud tampoco se reutiliza
        provider.completar_login(solicitud, usuario)

    access = _correr(provider.load_access_token(tokens.access_token))
    assert access.subject == "u-admin" and access.claims == {"email": "admin@x.cl"}
    assert _correr(provider.load_access_token("inventado")) is None

    rt = _correr(provider.load_refresh_token(cliente, tokens.refresh_token))
    nuevos = _correr(provider.exchange_refresh_token(cliente, rt, []))
    assert nuevos.access_token != tokens.access_token
    assert _correr(provider.load_refresh_token(cliente, tokens.refresh_token)) is None  # rotación

    assert not any(tokens.access_token in k or tokens.access_token in json.dumps(v)
                   for k, (v, _) in provider.store._datos.items())


@pytest.mark.parametrize("email,clave,mensaje", [
    ("admin@x.cl", "mala", "incorrectos"),
    ("ventas@x.cl", "ok", "no tiene acceso"),
    ("off@x.cl", "ok", "no tiene acceso"),
    ("", "", "Ingresa"),
])
def test_login_rechazado(entorno, email, clave, mensaje):
    with pytest.raises(LoginRechazado, match=mensaje):
        entorno[0].usuarios.autenticar(email, clave)


def test_usuario_mcp_primer_ingreso(entorno):
    provider, cognito, bd, usuarios = entorno
    # Clave temporal → Cognito pide clave nueva.
    desafio = provider.usuarios.autenticar("ia@x.cl", "temp")
    assert isinstance(desafio, DesafioClaveNueva) and desafio.email == "ia@x.cl"
    with pytest.raises(LoginRechazado, match="no coinciden"):
        provider.usuarios.completar_clave_nueva("ia@x.cl", desafio.session, "Clave1234", "Otra1234")
    with pytest.raises(LoginRechazado, match="requisitos"):
        provider.usuarios.completar_clave_nueva("ia@x.cl", desafio.session, "corta", "corta")
    usuario = provider.usuarios.completar_clave_nueva("ia@x.cl", desafio.session, "Clave1234", "Clave1234")
    assert isinstance(usuario, Usuario) and usuario.role == "MCP"
    # PENDING → ACTIVE con la función acotada.
    assert bd.activados == ["u-mcp"] and usuarios["sub-mcp"]["status"] == "ACTIVE"
    _, tokens = _tokens_para(provider, usuario)
    assert _correr(provider.load_access_token(tokens.access_token)).subject == "u-mcp"


def test_clave_temporal_de_rol_sin_acceso(entorno):
    provider, cognito, _, usuarios = entorno
    cognito.temporales["ventas@x.cl"] = "temp"
    with pytest.raises(LoginRechazado, match="no tiene acceso"):
        provider.usuarios.autenticar("ventas@x.cl", "temp")


def test_restablecer_clave(entorno):
    provider, cognito, _, _ = entorno
    provider.usuarios.pedir_codigo("Admin@x.cl")
    assert cognito.metadata_olvido == {"origen": "mcp"}
    with pytest.raises(LoginRechazado, match="no es correcto"):
        provider.usuarios.confirmar_codigo("admin@x.cl", "000000", "Clave1234", "Clave1234")
    with pytest.raises(LoginRechazado, match="no coinciden"):
        provider.usuarios.confirmar_codigo("admin@x.cl", "123456", "Clave1234", "x")
    provider.usuarios.confirmar_codigo("admin@x.cl", "123456", "Clave1234", "Clave1234")


def test_desactivar_corta_acceso(entorno):
    provider, _, _, usuarios = entorno
    cliente, tokens = _tokens_para(provider, provider.usuarios.autenticar("admin@x.cl", "ok"))
    usuarios["sub-admin"]["status"] = "DISABLED"
    provider.usuarios._cache.clear()  # simula que pasó la caché de 60 s
    assert _correr(provider.load_access_token(tokens.access_token)) is None
    rt = _correr(provider.load_refresh_token(cliente, tokens.refresh_token))
    with pytest.raises(TokenError):
        _correr(provider.exchange_refresh_token(cliente, rt, []))
