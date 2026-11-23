"""Servidor OAuth 2.1 del conector MCP (el que esperan claude.ai, Claude Code,
Cursor, Codex, …): registro dinámico de clientes, Authorization Code + PKCE y
refresh tokens con rotación.

Cognito no soporta registro dinámico, así que el conector emite sus propios tokens
opacos y delega la verificación de usuario y clave a Cognito en la página
``/login``. El SDK ``mcp`` valida PKCE, ``redirect_uri``, cliente y expiración en
``/token``; este provider solo persiste y decide quién entra.
"""
from __future__ import annotations

import secrets
import time
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from services.oauth_store import Store, hash_secreto
from services.usuarios import ServicioUsuarios, Usuario

TTL_SOLICITUD = 10 * 60
TTL_CODIGO = 5 * 60
TTL_ACCESS = 60 * 60
TTL_REFRESH = 30 * 24 * 60 * 60
TTL_CLIENTE = 365 * 24 * 60 * 60


class SolicitudInvalida(Exception):
    """La solicitud de autorización no existe o expiró."""


class AproClickOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, store: Store, usuarios: ServicioUsuarios, base_url: str) -> None:
        self.store = store
        self.usuarios = usuarios
        self.base_url = base_url.rstrip("/")

    # ------------------------------------------------------------------ clientes
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        datos = self.store.get(f"client#{client_id}")
        return OAuthClientInformationFull.model_validate(datos) if datos else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.put(f"client#{client_info.client_id}", client_info.model_dump(mode="json"), TTL_CLIENTE)

    # ---------------------------------------------------------------- autorizar
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        solicitud = secrets.token_urlsafe(24)
        self.store.put(
            f"req#{solicitud}",
            {"client_id": client.client_id, "params": params.model_dump(mode="json")},
            TTL_SOLICITUD,
        )
        return f"{self.base_url}/login?req={solicitud}"

    def ver_solicitud(self, solicitud: str) -> dict[str, Any]:
        datos = self.store.get(f"req#{solicitud}") if solicitud else None
        if not datos:
            raise SolicitudInvalida("La solicitud de acceso expiró. Vuelve a conectar desde tu aplicación.")
        return datos

    def completar_login(self, solicitud: str, usuario: Usuario) -> str:
        """Tras un login válido: emite el código y devuelve la URL de vuelta al cliente."""
        datos = self.store.pop(f"req#{solicitud}")
        if not datos:
            raise SolicitudInvalida("La solicitud de acceso expiró. Vuelve a conectar desde tu aplicación.")
        params = AuthorizationParams.model_validate(datos["params"])
        codigo = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=codigo,
            scopes=params.scopes or [],
            expires_at=time.time() + TTL_CODIGO,
            client_id=datos["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=usuario.id,
        )
        self.store.put(
            f"code#{hash_secreto(codigo)}",
            {"code": auth_code.model_dump(mode="json"), "email": usuario.email},
            TTL_CODIGO,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=codigo, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        datos = self.store.get(f"code#{hash_secreto(authorization_code)}")
        if not datos:
            return None
        return AuthorizationCode.model_validate({**datos["code"], "code": authorization_code})

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Uso único: si dos canjes compiten, solo uno encuentra el código.
        datos = self.store.pop(f"code#{hash_secreto(authorization_code.code)}")
        if not datos:
            raise _token_error("invalid_grant", "El código ya fue usado o expiró.")
        return self._emitir(client.client_id, authorization_code.scopes, authorization_code.subject,
                            datos.get("email"), authorization_code.resource)

    # ------------------------------------------------------------------ refresh
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        datos = self.store.get(f"rt#{hash_secreto(refresh_token)}")
        if not datos:
            return None
        return RefreshToken.model_validate({**datos["token"], "token": refresh_token})

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        datos = self.store.pop(f"rt#{hash_secreto(refresh_token.token)}")
        if not datos:
            raise _token_error("invalid_grant", "El refresh token ya fue usado o expiró.")
        return self._emitir(client.client_id, scopes or refresh_token.scopes, refresh_token.subject,
                            datos.get("email"), refresh_token.resource)

    # ------------------------------------------------------------------- access
    async def load_access_token(self, token: str) -> AccessToken | None:
        datos = self.store.get(f"at#{hash_secreto(token)}")
        if not datos:
            return None
        access = AccessToken.model_validate({**datos["token"], "token": token})
        if access.expires_at and access.expires_at < time.time():
            return None
        if not access.subject or self.usuarios.vigente(access.subject) is None:
            return None
        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        clave = "at" if isinstance(token, AccessToken) else "rt"
        self.store.delete(f"{clave}#{hash_secreto(token.token)}")

    # ------------------------------------------------------------------ helpers
    def _emitir(
        self, client_id: str, scopes: list[str], subject: str | None, email: str | None, resource: str | None
    ) -> OAuthToken:
        if not subject or self.usuarios.vigente(subject) is None:
            raise _token_error("invalid_grant", "El usuario ya no tiene acceso al conector.")
        ahora = int(time.time())
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(48)
        claims = {"email": email} if email else None
        self.store.put(
            f"at#{hash_secreto(access)}",
            {"token": AccessToken(token="", client_id=client_id, scopes=scopes, expires_at=ahora + TTL_ACCESS,
                                  resource=resource, subject=subject, claims=claims).model_dump(mode="json")},
            TTL_ACCESS,
        )
        self.store.put(
            f"rt#{hash_secreto(refresh)}",
            {"token": RefreshToken(token="", client_id=client_id, scopes=scopes, expires_at=ahora + TTL_REFRESH,
                                   resource=resource, subject=subject).model_dump(mode="json"),
             "email": email},
            TTL_REFRESH,
        )
        return OAuthToken(
            access_token=access,
            expires_in=TTL_ACCESS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )


def _token_error(codigo: str, descripcion: str) -> Exception:
    from mcp.server.auth.provider import TokenError

    return TokenError(error=codigo, error_description=descripcion)  # type: ignore[arg-type]
