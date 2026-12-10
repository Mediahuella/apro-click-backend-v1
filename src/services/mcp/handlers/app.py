"""App ASGI del conector MCP remoto de Apro Click.

En Lambda corre con uvicorn a través de AWS Lambda Web Adapter (ver ``run.sh``).
Rutas:
  - ``/mcp``: endpoint MCP (Streamable HTTP, sin estado, respuestas JSON).
  - ``/.well-known/*``, ``/register``, ``/authorize``, ``/token``, ``/revoke``: OAuth (SDK).
  - ``/login``: inicio de sesión con el usuario de Cognito de Apro Click.
  - ``/health``: chequeo de salud (lo usa Lambda Web Adapter).
"""
from __future__ import annotations

import functools
import logging
import os
import sys
from pathlib import Path

# ============================================================================
# CONFIGURAR PATHS PRIMERO
# ============================================================================
service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))
for _shared in (Path("/var/task/shared"), service_root / "shared"):
    if _shared.exists() and (_shared / "cognito").exists():
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        break

# ============================================================================
# IMPORTS DESPUES DE CONFIGURAR PATHS
# ============================================================================
import anyio  # noqa: E402
from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402

from mcp.types import ToolAnnotations  # noqa: E402

from services import tools, tools_productos  # noqa: E402
from services.login_page import (  # noqa: E402
    pagina_clave_nueva,
    pagina_codigo,
    pagina_login,
    pagina_mensaje,
    pagina_olvido,
)
from services.oauth_provider import AproClickOAuthProvider, SolicitudInvalida  # noqa: E402
from services.oauth_store import store_desde_entorno  # noqa: E402
from services.usuarios import DesafioClaveNueva, LoginRechazado, ServicioUsuarios, Usuario  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger("aproclick-mcp")

BASE_URL = (os.environ.get("MCP_PUBLIC_BASE_URL") or "http://localhost:8080").rstrip("/")

INSTRUCCIONES = (
    "Consultas de solo lectura sobre Apro Click (BD PostgreSQL del CRM B2B) y su tienda "
    "Shopify (aproclick.myshopify.com, producción). Usa primero las herramientas específicas "
    "(buscar_empresas, ver_empresa, listar_cotizaciones, ver_cotizacion, listar_pedidos, "
    "shopify_*). Para preguntas ad hoc usa esquema_bd y luego consultar_sql. Montos de pedidos: "
    "subtotal_price = neto sin IVA ni despacho. Fechas en UTC; la operación es en America/Santiago. "
    "Los datos incluyen información personal de clientes: no los compartas fuera de lo pedido. "
    "Las herramientas marcadas [Requiere permiso …] (productos, colecciones y canales de venta) solo "
    "funcionan para usuarios con ese permiso; las de escritura cambian la tienda PRODUCTIVA: confirma "
    "con el usuario antes de crear, editar, publicar o eliminar, y nunca borres sin confirmación explícita."
)

store = store_desde_entorno()
usuarios = ServicioUsuarios()
provider = AproClickOAuthProvider(store, usuarios, BASE_URL)

mcp = FastMCP(
    "aproclick",
    instructions=INSTRUCCIONES,
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=BASE_URL,
        resource_server_url=f"{BASE_URL}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        # Los tokens solo los emite este servidor y para este recurso; no todos los
        # clientes mandan `resource` (RFC 8707), así que no se exige.
        validate_token_resource=False,
    ),
    host="0.0.0.0",
    stateless_http=True,
    json_response=True,
)


class PermisoDenegado(ValueError):
    """El usuario no tiene el permiso que exige la herramienta."""


def _exigir_permiso(permiso: str | None, subject: str | None) -> None:
    """Las herramientas de ``tools_productos`` exigen un permiso de ``users.mcp_permissions``,
    releído con la caché corta de ``ServicioUsuarios`` (quitarlo corta el acceso en ≤ 60 s)."""
    if not permiso:
        return
    usuario = usuarios.vigente(subject) if subject else None
    if usuario is None or not usuario.tiene(permiso):
        raise PermisoDenegado(
            f"No tienes el permiso «{permiso}» en el conector. Pide a un administrador de Apro Click que te lo asigne."
        )


def _con_auditoria(fn):
    """Revisa el permiso, registra quién llama qué (sin resultados) y corre la herramienta en un hilo."""
    permiso = getattr(fn, "permiso", None)

    @functools.wraps(fn)
    async def envoltura(*args, **kwargs):
        token = get_access_token()
        subject = token.subject if token else None
        email = (token.claims or {}).get("email") if token else None
        logger.info("tool=%s usuario=%s args=%s", fn.__name__, email or subject or "-", kwargs)
        await anyio.to_thread.run_sync(_exigir_permiso, permiso, subject)
        try:
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
        except (tools.ConsultaRechazada, tools_productos.ErrorShopify):
            raise
        except Exception:
            logger.exception("tool=%s falló", fn.__name__)
            raise

    return envoltura


def _anotaciones(fn) -> ToolAnnotations:
    if not getattr(fn, "permiso", None) or getattr(fn, "lectura", False):
        return ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=bool(getattr(fn, "destructiva", False)),
                           idempotentHint=False, openWorldHint=False)


for _herramienta in [*tools.HERRAMIENTAS, *tools_productos.HERRAMIENTAS]:
    mcp.tool(name=_herramienta.__name__, description=_herramienta.__doc__,
             annotations=_anotaciones(_herramienta))(_con_auditoria(_herramienta))


_CABECERAS_LOGIN = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    # Sin `form-action`: Chrome lo aplica también a la redirección final hacia el
    # cliente (p. ej. http://localhost:<puerto>/callback de Claude Code) y la bloquearía.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src https://cdn.shopify.com; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}


def _html(contenido: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(contenido, status_code=status, headers=_CABECERAS_LOGIN)


async def _nombre_cliente(client_id: str) -> str:
    cliente = await provider.get_client(client_id)
    return (cliente.client_name if cliente else None) or "Una aplicación"


_EXPIRADA = ("Solicitud expirada", "La solicitud de acceso expiró. Vuelve a conectar desde tu aplicación.")


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    """Login del conector: ingresar, crear la clave en el primer ingreso y restablecerla.

    Todas las pantallas viajan con ``req`` (la solicitud OAuth pendiente); al
    terminar con un usuario válido se emite el código y se vuelve al cliente.
    """
    if request.method == "GET":
        solicitud = request.query_params.get("req", "")
        try:
            datos = provider.ver_solicitud(solicitud)
        except SolicitudInvalida:
            return _html(pagina_mensaje(*_EXPIRADA), 400)
        if request.query_params.get("paso") == "olvido":
            return _html(pagina_olvido(solicitud=solicitud))
        return _html(pagina_login(solicitud=solicitud, cliente=await _nombre_cliente(datos["client_id"])))

    form = await request.form()
    campo = lambda nombre: str(form.get(nombre, ""))  # noqa: E731
    solicitud, accion, email = campo("req"), campo("accion") or "login", campo("email").strip()
    try:
        datos = provider.ver_solicitud(solicitud)
    except SolicitudInvalida:
        return _html(pagina_mensaje(*_EXPIRADA), 400)
    cliente = await _nombre_cliente(datos["client_id"])

    try:
        if accion == "olvido":
            await anyio.to_thread.run_sync(usuarios.pedir_codigo, email)
            logger.info("codigo de restablecer pedido email=%s", email)
            return _html(pagina_codigo(solicitud=solicitud, email=email))
        if accion == "codigo":
            await anyio.to_thread.run_sync(
                usuarios.confirmar_codigo, email, campo("codigo"), campo("password"), campo("confirmacion")
            )
            logger.info("clave restablecida email=%s", email)
            return _html(pagina_login(solicitud=solicitud, cliente=cliente, email=email,
                                      ok="Tu clave se actualizó. Ingresa con la clave nueva."))
        if accion == "clave_nueva":
            resultado: Usuario | DesafioClaveNueva = await anyio.to_thread.run_sync(
                usuarios.completar_clave_nueva, email, campo("session"), campo("password"), campo("confirmacion")
            )
        else:
            resultado = await anyio.to_thread.run_sync(usuarios.autenticar, email, campo("password"))
    except LoginRechazado as exc:
        logger.info("login rechazado accion=%s email=%s motivo=%s", accion, email, exc)
        if accion == "olvido":
            return _html(pagina_olvido(solicitud=solicitud, email=email, error=str(exc)), 400)
        if accion == "codigo":
            return _html(pagina_codigo(solicitud=solicitud, email=email, error=str(exc)), 400)
        if accion == "clave_nueva" and "expiró" not in str(exc):
            return _html(pagina_clave_nueva(solicitud=solicitud, email=email, session=campo("session"),
                                            error=str(exc)), 400)
        return _html(pagina_login(solicitud=solicitud, cliente=cliente, email=email, error=str(exc)), 401)
    except Exception:
        logger.exception("login falló accion=%s email=%s", accion, email)
        return _html(pagina_login(solicitud=solicitud, cliente=cliente, email=email,
                                  error="No se pudo completar la operación. Intenta de nuevo."), 500)

    if isinstance(resultado, DesafioClaveNueva):
        return _html(pagina_clave_nueva(solicitud=solicitud, email=resultado.email, session=resultado.session))
    try:
        destino = provider.completar_login(solicitud, resultado)
    except SolicitudInvalida:
        return _html(pagina_mensaje(*_EXPIRADA), 400)
    logger.info("login ok email=%s rol=%s cliente=%s", resultado.email, resultado.role, cliente)
    return RedirectResponse(destino, status_code=302, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> Response:
    return JSONResponse({"status": "ok", "service": "mcp"})


app = mcp.streamable_http_app()
