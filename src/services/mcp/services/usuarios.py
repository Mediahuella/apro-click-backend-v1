"""Quién puede usar el conector MCP y cómo inicia sesión.

Entran los usuarios de Cognito de Apro Click con rol SUPERADMIN, ADMIN o MCP
(«Conector IA»: solo usa el conector, no el panel) y estado ACTIVE o PENDING
(recién creado: su primer login en el conector lo activa).

La clave la valida Cognito (``admin_initiate_auth``, el mismo flujo del login del
panel). Como un usuario MCP no entra al panel, el conector también resuelve:
  - el cambio de la clave temporal (desafío ``NEW_PASSWORD_REQUIRED``);
  - el restablecimiento de clave con código por correo (el correo lo arma el trigger
    CustomMessage del pool con ``clientMetadata.origen = "mcp"``).

El rol y el estado se leen de la BD en cada login y, con una caché corta, en cada
request MCP: desactivar a alguien en el panel le corta el acceso.
"""
from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from typing import Any

ROLES_PERMITIDOS = frozenset({"SUPERADMIN", "ADMIN", "MCP"})
#: Permisos extra por usuario (``users.mcp_permissions``, migración 036). Se asignan
#: a mano a cada usuario; ningún rol los trae por defecto.
PERMISOS_VALIDOS = frozenset({"read_products", "write_products", "write_price_lists"})
ESTADOS_PERMITIDOS = frozenset({"ACTIVE", "PENDING"})
_CACHE_SEGUNDOS = 60

REQUISITOS_CLAVE = "Mínimo 8 caracteres, con mayúsculas, minúsculas y números."


@dataclass(frozen=True)
class Usuario:
    id: str
    email: str
    nombre: str
    role: str
    permisos: frozenset[str] = frozenset()

    def tiene(self, permiso: str) -> bool:
        return permiso in self.permisos


@dataclass(frozen=True)
class DesafioClaveNueva:
    """Cognito pide reemplazar la clave temporal antes de entregar tokens."""

    email: str
    session: str


class LoginRechazado(Exception):
    """Mensaje apto para mostrar en la página de login."""


# --------------------------------------------------------------------------- #
# Cognito
# --------------------------------------------------------------------------- #
# No se usa ``shared/cognito/client.py``: depende de Powertools, y el layer de
# Powertools pisa el ``typing_extensions`` que necesitan ``mcp``/``anyio``.
def _cognito():
    import boto3

    return boto3.client("cognito-idp", region_name=os.environ.get("REGION") or os.environ.get("AWS_REGION"))


class CognitoMcp:
    def iniciar(self, email: str, clave: str) -> dict[str, Any]:
        return _cognito().admin_initiate_auth(
            UserPoolId=os.environ["COGNITO_USER_POOL_ID"],
            ClientId=os.environ["COGNITO_APP_CLIENT_ID"],
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": email, "PASSWORD": clave},
        )

    def clave_nueva(self, email: str, session: str, clave: str) -> dict[str, Any]:
        return _cognito().admin_respond_to_auth_challenge(
            UserPoolId=os.environ["COGNITO_USER_POOL_ID"],
            ClientId=os.environ["COGNITO_APP_CLIENT_ID"],
            ChallengeName="NEW_PASSWORD_REQUIRED",
            Session=session,
            ChallengeResponses={"USERNAME": email, "NEW_PASSWORD": clave},
        )

    def olvide_clave(self, email: str) -> dict[str, Any]:
        return _cognito().forgot_password(
            ClientId=os.environ["COGNITO_APP_CLIENT_ID"],
            Username=email,
            ClientMetadata={"origen": "mcp"},
        )

    def confirmar_olvido(self, email: str, codigo: str, clave: str) -> dict[str, Any]:
        return _cognito().confirm_forgot_password(
            ClientId=os.environ["COGNITO_APP_CLIENT_ID"],
            Username=email,
            ConfirmationCode=codigo,
            Password=clave,
        )


# --------------------------------------------------------------------------- #
# Base de datos (rol de solo lectura + función acotada de activación)
# --------------------------------------------------------------------------- #
class UsuariosBd:
    def buscar(self, columna: str, valor: str) -> dict[str, Any] | None:
        from services.tools import filas

        assert columna in {"id", "cognito_sub", "email"}
        condicion = "lower(email) = lower(%(v)s)" if columna == "email" else f"{columna}::text = %(v)s"
        resultado = filas(
            f"""SELECT id, email, given_name, family_name, role, status,
                       coalesce(mcp_permissions, '{{}}') AS mcp_permissions
                  FROM users WHERE {condicion} LIMIT 1""",
            {"v": valor},
        )
        return resultado[0] if resultado else None

    def activar(self, user_id: str) -> None:
        """PENDING → ACTIVE vía ``mcp_activar_usuario`` (SECURITY DEFINER, ver
        ``scripts/crear_rol_mcp_readonly.py``): la única escritura del conector."""
        import psycopg2

        from services.tools import _dsn

        conn = psycopg2.connect(_dsn(), connect_timeout=10, application_name="aproclick-mcp-activacion")
        try:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ WRITE")
                cur.execute("SELECT public.mcp_activar_usuario(%s::uuid)", (user_id,))
            conn.commit()
        finally:
            conn.close()


def _payload_jwt(token: str) -> dict[str, Any]:
    # El token viene directo de Cognito por la llamada server-side: no hace falta
    # verificar la firma para leer `sub`.
    cuerpo = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)))


def _permitido(fila: dict[str, Any] | None) -> bool:
    return bool(
        fila
        and str(fila.get("status", "")).upper() in ESTADOS_PERMITIDOS
        and str(fila.get("role", "")).upper() in ROLES_PERMITIDOS
    )


def _a_usuario(fila: dict[str, Any] | None) -> Usuario | None:
    if not _permitido(fila):
        return None
    assert fila is not None
    nombre = f"{fila.get('given_name') or ''} {fila.get('family_name') or ''}".strip()
    permisos = frozenset(p.strip().lower() for p in (fila.get("mcp_permissions") or [])) & PERMISOS_VALIDOS
    return Usuario(id=str(fila["id"]), email=fila["email"], nombre=nombre, role=str(fila["role"]).upper(),
                   permisos=permisos)


_SIN_ACCESO = (
    "Tu usuario no tiene acceso al conector. Pide a un administrador de Apro Click que te asigne "
    "el rol «Conector IA»."
)


def _codigo_error(exc: Exception) -> str:
    return getattr(exc, "response", {}).get("Error", {}).get("Code", "")


class ServicioUsuarios:
    def __init__(self, cognito: Any | None = None, bd: Any | None = None) -> None:
        self._cognito = cognito or CognitoMcp()
        self._bd = bd or UsuariosBd()
        self._cache: dict[str, tuple[Usuario | None, float]] = {}

    # ------------------------------------------------------------------ login
    def autenticar(self, email: str, clave: str) -> Usuario | DesafioClaveNueva:
        email = email.strip().lower()
        if not email or not clave:
            raise LoginRechazado("Ingresa tu correo y tu clave.")
        try:
            resp = self._cognito.iniciar(email, clave)
        except Exception as exc:  # botocore ClientError y similares
            codigo = _codigo_error(exc)
            if codigo in {"NotAuthorizedException", "UserNotFoundException"}:
                raise LoginRechazado("Correo o clave incorrectos.") from exc
            if codigo == "PasswordResetRequiredException":
                raise LoginRechazado("Debes restablecer tu clave: usa «¿Olvidaste tu clave?».") from exc
            if codigo == "TooManyRequestsException":
                raise LoginRechazado("Demasiados intentos. Espera unos minutos.") from exc
            raise
        if resp.get("ChallengeName") == "NEW_PASSWORD_REQUIRED":
            # Antes de pedir la clave nueva, confirmar que el usuario puede usar el conector.
            if not _permitido(self._bd.buscar("email", email)):
                raise LoginRechazado(_SIN_ACCESO)
            return DesafioClaveNueva(email=email, session=resp["Session"])
        if resp.get("ChallengeName"):
            raise LoginRechazado("Tu cuenta requiere un paso adicional que el conector no soporta.")
        return self._usuario_desde_tokens(resp)

    def completar_clave_nueva(self, email: str, session: str, clave: str, confirmacion: str) -> Usuario:
        if clave != confirmacion:
            raise LoginRechazado("Las claves no coinciden.")
        try:
            resp = self._cognito.clave_nueva(email.strip().lower(), session, clave)
        except Exception as exc:
            codigo = _codigo_error(exc)
            if codigo == "InvalidPasswordException":
                raise LoginRechazado(f"La clave no cumple los requisitos. {REQUISITOS_CLAVE}") from exc
            if codigo in {"NotAuthorizedException", "CodeMismatchException", "ExpiredCodeException"}:
                raise LoginRechazado("La sesión expiró. Vuelve a ingresar con tu clave temporal.") from exc
            raise
        return self._usuario_desde_tokens(resp)

    def _usuario_desde_tokens(self, resp: dict[str, Any]) -> Usuario:
        id_token = resp.get("AuthenticationResult", {}).get("IdToken")
        if not id_token:
            raise LoginRechazado("No se pudo iniciar sesión. Intenta de nuevo.")
        fila = self._bd.buscar("cognito_sub", _payload_jwt(id_token).get("sub", ""))
        usuario = _a_usuario(fila)
        if usuario is None:
            raise LoginRechazado(_SIN_ACCESO)
        assert fila is not None
        if str(fila.get("status", "")).upper() == "PENDING":
            self._bd.activar(usuario.id)
        self._cache[usuario.id] = (usuario, time.time())
        return usuario

    # ------------------------------------------------------- restablecer clave
    def pedir_codigo(self, email: str) -> None:
        email = email.strip().lower()
        if not email:
            raise LoginRechazado("Ingresa tu correo.")
        try:
            self._cognito.olvide_clave(email)
        except Exception as exc:
            codigo = _codigo_error(exc)
            if codigo == "NotAuthorizedException":
                raise LoginRechazado(
                    "Tu cuenta aún usa la clave temporal del correo de bienvenida: ingresa con ella."
                ) from exc
            if codigo in {"LimitExceededException", "TooManyRequestsException"}:
                raise LoginRechazado("Demasiados intentos. Espera unos minutos.") from exc
            if codigo in {"UserNotFoundException", "InvalidParameterException"}:
                return  # no revelar si el correo existe
            raise

    def confirmar_codigo(self, email: str, codigo: str, clave: str, confirmacion: str) -> None:
        if clave != confirmacion:
            raise LoginRechazado("Las claves no coinciden.")
        try:
            self._cognito.confirmar_olvido(email.strip().lower(), codigo.strip(), clave)
        except Exception as exc:
            error = _codigo_error(exc)
            if error == "CodeMismatchException":
                raise LoginRechazado("El código no es correcto.") from exc
            if error == "ExpiredCodeException":
                raise LoginRechazado("El código expiró. Pide uno nuevo.") from exc
            if error == "InvalidPasswordException":
                raise LoginRechazado(f"La clave no cumple los requisitos. {REQUISITOS_CLAVE}") from exc
            if error in {"LimitExceededException", "TooManyRequestsException"}:
                raise LoginRechazado("Demasiados intentos. Espera unos minutos.") from exc
            if error == "UserNotFoundException":
                raise LoginRechazado("El código no es correcto.") from exc
            raise

    # ---------------------------------------------------------------- vigencia
    def vigente(self, user_id: str) -> Usuario | None:
        """Usuario si sigue habilitado y con rol permitido (caché de 60 s)."""
        cacheado = self._cache.get(user_id)
        if cacheado and time.time() - cacheado[1] < _CACHE_SEGUNDOS:
            return cacheado[0]
        usuario = _a_usuario(self._bd.buscar("id", user_id))
        self._cache[user_id] = (usuario, time.time())
        return usuario
