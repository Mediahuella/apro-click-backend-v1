"""Envío de emails vía AWS SES — utilidad compartida entre servicios.

Los correos usan la plantilla de AproClick de noviembre de 2026
(`docs/correos-aproclick.html`): cabecera grafito con los logos de AproClick y
APRO, franja de estado en los avisos internos, contenido en tablas con estilos
en línea (600 px) y pie grafito. Cada ``notify_*`` arma su contenido con los
componentes de abajo (``_antetitulo``, ``_titulo``, ``_datos``, ``_boton``…) y
lo envuelve con ``_correo``.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from functools import lru_cache
from html import escape

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Identidad visual
# ---------------------------------------------------------------------------
#: Logo blanco de AproClick para la cabecera y el pie grafito (Shopify Files).
LOGO_APROCLICK_BLANCO_URL = (
    "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_AproClick_email_blanco.png?v=1795463040"
)
#: Logo verde de APRO para «Un portal de» en la cabecera (Shopify Files).
LOGO_APRO_VERDE_URL = (
    "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_Apro_email_verde.png?v=1795463041"
)
#: Dominio del panel en Amplify (app d3izi7o15twsib). admin.aproclick.cl no existe en DNS.
ADMIN_PANEL_URL = "https://aproclick.mediahuella.com"
STORE_URL = "https://www.aproclick.cl"
#: Página de pedidos y cotizaciones del cliente (Shopify redirige a la cuenta).
STORE_ACCOUNT_URL = f"{STORE_URL}/account"

MORADO = "#8448B8"
MORADO_OSCURO = "#6E3A9C"
MORADO_CLARO = "#EBDDF6"
FONDO = "#F6F0FB"
FONDO_CAJA = "#FBF8FE"
GRAFITO = "#25272C"
TEXTO = "#1E1F25"
TEXTO_SUAVE = "#5F5B6A"
BORDE_TARJETA = "#E7E3EE"
PIE_TEXTO = "#B9B6C0"
PIE_ENLACE = "#D9C2EC"

FUENTE_TITULO = "Roboto,'Helvetica Neue',Helvetica,Arial,sans-serif"
FUENTE_TEXTO = "'Open Sans','Helvetica Neue',Helvetica,Arial,sans-serif"
FUENTE_MONO = "Menlo,Consolas,'Courier New',monospace"

#: Tonos de la franja de estado y de las etiquetas: (fondo, texto).
TONOS = {
    "info": (MORADO_CLARO, MORADO_OSCURO),
    "ok": ("#E3F4EA", "#1E7B4C"),
    "error": ("#FDECEA", "#B42318"),
    "pendiente": ("#FFF4E0", "#A35F00"),
}

#: Motivo de envío que va en el pie, según quién recibe el correo.
PIE_CLIENTE = "Recibiste este correo porque tu cuenta o solicitud está vinculada a AproClick."
PIE_ADMINS = "Recibes este aviso porque tu usuario del panel tiene rol ADMIN o SUPERADMIN."
PIE_EQUIPO = (
    "Recibes este aviso porque tu usuario del panel tiene rol ADMIN o SUPERADMIN, "
    "o porque eres el vendedor asignado a esta empresa."
)
PIE_ACCESO = "Recibiste este correo porque se pidió un acceso con tu correo en AproClick."

# Constantes de la plantilla anterior. Siguen aquí porque las usan la página de
# login del conector MCP (`services/mcp/services/login_page.py`) y la campaña
# `scripts/campana_credito_apro.py`, que todavía no se pasaron al diseño nuevo.
LOGO_URL = "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_AProClick-Black_48.png?v=1778514883"
LOGO_APRO_URL = "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_Apro_email.png?v=1790600979"
BRAND_PRIMARY = "#0B5FFF"
BRAND_BUTTON = "#AC71C7"
BRAND_DARK = "#0A1A2F"
BG_PAGE = "#F4F6FB"
BG_CARD = "#FFFFFF"
TEXT_BODY = "#2B3445"
TEXT_MUTED = "#6B7280"
BORDER = "#E5E7EB"


@lru_cache(maxsize=1)
def _ses():
    region = os.environ.get("SES_REGION", "us-east-1")
    return boto3.client("ses", region_name=region)


# ---------------------------------------------------------------------------
# Armazón del correo
# ---------------------------------------------------------------------------
_ESTILOS_MOVIL = """
  body { margin:0; padding:0; }
  img { border:0; outline:none; text-decoration:none; }
  table { border-collapse:separate; }
  @media (max-width:620px) {
    .fuera { padding:0 !important; }
    .tarjeta, .esq { border-radius:0 !important; }
    .tarjeta { border-left:0 !important; border-right:0 !important; }
    .px { padding-left:22px !important; padding-right:22px !important; }
    .h1 { font-size:27px !important; }
    .h1-chico { font-size:22px !important; }
    .boton, .boton td { width:100% !important; }
    .boton a { display:block !important; padding-left:12px !important; padding-right:12px !important; }
    .dato-l, .dato-v { display:block !important; width:auto !important; }
    .dato-l { padding-bottom:0 !important; border-bottom:0 !important; }
    .dato-v { padding-top:2px !important; }
    .portal-txt { display:none !important; }
  }
"""

#: Relleno tras el texto de vista previa: evita que el cliente de correo
#: complete la vista previa con el texto del cuerpo.
_RELLENO_PREVIA = "&#847;&zwnj;&nbsp;" * 60


def _correo(
    *,
    asunto: str,
    previa: str,
    contenido: str,
    pie: str = PIE_CLIENTE,
    aviso: tuple[str, str] | None = None,
) -> str:
    """Envuelve ``contenido`` en el armazón de AproClick.

    ``aviso`` = ``(tono, texto)`` pone bajo la cabecera la franja de estado de
    los avisos internos (tonos en ``TONOS``); sin él va la línea morada de los
    correos al cliente. ``pie`` es el motivo de envío que se lee al final.
    """
    if aviso:
        tono, texto_aviso = aviso
        fondo, color = TONOS[tono]
        franja = (
            f'<tr><td class="px" bgcolor="{fondo}" style="background:{fondo};padding:11px 36px;'
            f"font-family:{FUENTE_TEXTO};font-size:13px;line-height:1.4;font-weight:700;color:{color};\">"
            f'<span style="font-size:10px;">&#9679;</span>&nbsp; {escape(texto_aviso)}</td></tr>'
        )
    else:
        franja = (
            f'<tr><td bgcolor="{MORADO}" height="4" style="background:{MORADO};height:4px;'
            'font-size:0;line-height:0;">&nbsp;</td></tr>'
        )
    anio = datetime.now().year
    return f"""<!DOCTYPE html>
<html lang="es" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="color-scheme" content="light only">
<meta name="supported-color-schemes" content="light only">
<title>{escape(asunto)}</title>
<!--[if mso]><xml><o:OfficeDocumentSettings><o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml><![endif]-->
<link href="https://fonts.googleapis.com/css2?family=Roboto:ital,wght@0,700;0,800;1,400&family=Open+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>{_ESTILOS_MOVIL}</style>
</head>
<body style="margin:0;padding:0;background:{FONDO};">
<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;color:{FONDO};">{escape(previa)}{_RELLENO_PREVIA}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{FONDO}" style="background:{FONDO};">
<tr><td align="center" class="fuera" style="padding:32px 12px;">

<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" class="tarjeta" style="width:100%;max-width:600px;background:#FFFFFF;border:1px solid {BORDE_TARJETA};border-radius:12px;">

  <!-- CABECERA -->
  <tr><td class="px esq" bgcolor="{GRAFITO}" style="background:{GRAFITO};padding:22px 36px;border-radius:11px 11px 0 0;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
      <td align="left" valign="middle">
        <a href="{STORE_URL}" style="text-decoration:none;"><img src="{LOGO_APROCLICK_BLANCO_URL}" alt="AproClick" width="138" height="34" style="display:block;width:138px;height:34px;"></a>
      </td>
      <td align="right" valign="middle" style="font-family:{FUENTE_TEXTO};font-size:11px;line-height:1;color:{PIE_TEXTO};white-space:nowrap;">
        <span class="portal-txt">Un portal de&nbsp;&nbsp;</span><img src="{LOGO_APRO_VERDE_URL}" alt="APRO" width="78" height="20" style="display:inline-block;width:78px;height:20px;vertical-align:middle;">
      </td>
    </tr></table>
  </td></tr>
  {franja}

  <!-- CONTENIDO -->
  <tr><td class="px" style="padding:36px 36px 38px 36px;font-family:{FUENTE_TEXTO};font-size:15px;line-height:1.6;color:{TEXTO};">
{contenido}
  </td></tr>

  <!-- PIE -->
  <tr><td class="px esq" bgcolor="{GRAFITO}" style="background:{GRAFITO};padding:28px 36px 30px 36px;border-radius:0 0 11px 11px;font-family:{FUENTE_TEXTO};font-size:12px;line-height:1.6;color:{PIE_TEXTO};">
    <img src="{LOGO_APROCLICK_BLANCO_URL}" alt="AproClick" width="97" height="24" style="display:block;width:97px;height:24px;margin:0 0 12px 0;">
    <p style="margin:0 0 10px 0;color:#FFFFFF;font-weight:600;">La tienda online de APRO para empresas.</p>
    <p style="margin:0 0 10px 0;">{escape(pie)}</p>
    <p style="margin:0;"><a href="{STORE_URL}" style="color:{PIE_ENLACE};text-decoration:underline;">aproclick.cl</a> &nbsp;&middot;&nbsp; &copy; APRO Seguridad Industrial {anio}</p>
  </td></tr>

</table>

</td></tr>
</table>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Componentes del contenido
# ---------------------------------------------------------------------------
# Convención: los componentes que reciben ``html`` no escapan (el llamador arma
# el HTML con ``_b``/``escape``); los que reciben ``texto`` sí escapan.

def _b(texto: str) -> str:
    """Texto destacado en negrita."""
    return f'<b style="font-weight:700;color:{TEXTO};">{escape(texto)}</b>'


def _antetitulo(texto: str) -> str:
    """Antetítulo morado con las tres barras de la marca."""
    return (
        f'<p style="margin:0 0 12px 0;font-family:{FUENTE_TITULO};font-size:12px;line-height:1.3;'
        f'font-weight:700;letter-spacing:2px;text-transform:uppercase;color:{MORADO_OSCURO};">'
        f'<span style="font-style:italic;font-weight:800;letter-spacing:-1px;color:{MORADO};">///</span>'
        f"&nbsp;&nbsp;{escape(texto)}</p>"
    )


def _titulo(principal: str, acento: str, *, chico: bool = False) -> str:
    """Título en mayúsculas con la segunda parte en cursiva morada.

    Los avisos internos usan la versión ``chico`` (una línea, 25 px); los
    correos al cliente, la grande (dos líneas, 32 px).
    """
    clase, tamano, corte = ("h1-chico", 25, " ") if chico else ("h1", 32, "<br>")
    return (
        f'<h1 class="{clase}" style="margin:0 0 18px 0;font-family:{FUENTE_TITULO};font-size:{tamano}px;'
        f"line-height:1.08;font-weight:800;letter-spacing:-0.3px;text-transform:uppercase;color:{TEXTO};\">"
        f"{escape(principal)}{corte}"
        f'<span style="font-style:italic;font-weight:400;text-transform:none;color:{MORADO};">{escape(acento)}</span></h1>'
    )


def _p(html: str, *, margen: str = "0 0 10px 0", suave: bool = False) -> str:
    estilo = f"margin:{margen};" + (f"color:{TEXTO_SUAVE};font-size:14px;" if suave else "")
    return f'<p style="{estilo}">{html}</p>'


def _saludo(nombre: str | None) -> str:
    nombre = (nombre or "").strip()
    return _p(f"Hola {escape(nombre)}:" if nombre else "Hola:", margen="0 0 14px 0")


def _subtitulo(texto: str) -> str:
    return (
        f'<p style="margin:22px 0 12px 0;font-family:{FUENTE_TITULO};font-size:12px;line-height:1.3;'
        f'font-weight:700;letter-spacing:1.6px;text-transform:uppercase;color:{TEXTO_SUAVE};">{escape(texto)}</p>'
    )


def _estado(texto: str, tono: str) -> str:
    """Etiqueta redondeada de estado (Pagado, Rechazada…)."""
    fondo, color = TONOS[tono]
    return (
        f'<span style="display:inline-block;padding:3px 11px;border-radius:999px;background:{fondo};'
        f'color:{color};font-size:12px;line-height:1.5;font-weight:700;">{escape(texto)}</span>'
    )


def _codigo(texto: str) -> str:
    """Etiqueta de Shopify u otro identificador técnico dentro de un párrafo."""
    return (
        f'<span style="font-family:{FUENTE_MONO};font-size:13px;background:{FONDO};padding:1px 6px;'
        f'border-radius:4px;">{escape(texto)}</span>'
    )


def _id_tecnico(texto: str) -> str:
    """UUID u otro ID largo dentro de la tabla de datos."""
    return (
        f'<span style="font-family:{FUENTE_MONO};font-size:12px;font-weight:400;color:{TEXTO_SUAVE};">'
        f"{escape(texto)}</span>"
    )


def _mailto(email: str) -> str:
    return (
        f'<a href="mailto:{escape(email, quote=True)}" style="color:{MORADO_OSCURO};'
        f'text-decoration:underline;">{escape(email)}</a>'
    )


def _datos(filas: list[tuple[str, str]]) -> str:
    """Tabla de datos (etiqueta → valor). Los valores van como HTML ya escapado."""
    celdas = ""
    for i, (etiqueta, valor) in enumerate(filas):
        borde = f"border-bottom:1px solid {MORADO_CLARO};" if i < len(filas) - 1 else ""
        celdas += (
            f'<tr><td class="dato-l" width="42%" valign="top" style="padding:12px 0 12px 0;{borde}'
            f"font-family:{FUENTE_TITULO};font-size:11px;line-height:1.7;font-weight:700;letter-spacing:1.2px;"
            f'text-transform:uppercase;color:{TEXTO_SUAVE};">{escape(etiqueta)}</td>'
            f'<td class="dato-v" valign="top" style="padding:12px 0 12px 0;{borde}font-size:15px;'
            f'line-height:1.45;font-weight:600;color:{TEXTO};">{valor}</td></tr>'
        )
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{FONDO_CAJA}" '
        f'style="background:{FONDO_CAJA};border:1px solid {MORADO_CLARO};border-radius:10px;margin:6px 0 22px 0;">'
        f'<tr><td style="padding:6px 20px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0">{celdas}</table></td></tr></table>'
    )


def _boton(texto: str, url: str, *, margen: str = "0", secundario: bool = False) -> str:
    """Botón con flecha. El secundario (blanco con borde) va dentro de cajas moradas."""
    fondo, borde, color = ("#FFFFFF", MORADO_CLARO, MORADO_OSCURO) if secundario else (MORADO, MORADO, "#FFFFFF")
    return (
        f'<table role="presentation" class="boton" cellpadding="0" cellspacing="0" border="0" style="margin:{margen};">'
        f'<tr><td align="center" bgcolor="{fondo}" style="background:{fondo};border:1px solid {borde};'
        f'border-radius:6px;mso-padding-alt:14px 28px;"><a href="{escape(url, quote=True)}" '
        f'style="display:inline-block;padding:14px 28px;font-family:{FUENTE_TITULO};font-size:14px;line-height:1.2;'
        f"font-weight:700;letter-spacing:0.6px;text-transform:uppercase;color:{color};text-decoration:none;"
        f'border-radius:6px;">{escape(texto)}&nbsp;&nbsp;&rarr;</a></td></tr></table>'
    )


def _pasos(pasos: list[str]) -> str:
    """Pasos numerados en círculos morados. Cada paso va como HTML."""
    filas = ""
    for n, paso in enumerate(pasos, start=1):
        filas += (
            '<tr><td width="40" valign="top" style="padding:0 0 12px 0;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td width="28" height="28" align="center" valign="middle" bgcolor="{MORADO}" style="background:{MORADO};'
            f"border-radius:14px;font-family:{FUENTE_TITULO};font-size:13px;line-height:28px;font-weight:700;"
            f'color:#FFFFFF;">{n}</td></tr></table></td>'
            f'<td valign="top" style="padding:3px 0 12px 0;font-size:15px;line-height:1.5;color:{TEXTO};">{paso}</td></tr>'
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:4px 0 10px 0;">{filas}</table>'
    )


def _caja(titulo: str, html: str, *, margen: str = "26px 0 0 0") -> str:
    """Caja morada clara con título (motivo de rechazo, invitación a pedir crédito)."""
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{FONDO}" '
        f'style="background:{FONDO};border-radius:10px;margin:{margen};"><tr><td style="padding:20px 22px 22px 22px;">'
        f'<p style="margin:0 0 6px 0;font-family:{FUENTE_TITULO};font-size:16px;line-height:1.3;font-weight:700;'
        f'color:{TEXTO};">{escape(titulo)}</p>{html}</td></tr></table>'
    )


def _separador() -> str:
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td height="1" style="height:1px;font-size:0;line-height:0;border-top:1px solid {BORDE_TARJETA};">&nbsp;</td>'
        "</tr></table>"
    )


def _layout(
    preheader: str,
    content_html: str,
    cta: tuple[str, str] | None = None,
    portal_apro: bool = False,
) -> str:
    """Armazón de la plantilla anterior: solo lo usa `scripts/campana_credito_apro.py`.

    Los correos de la plataforma usan ``_correo``. ``portal_apro`` se acepta por
    compatibilidad: el armazón nuevo ya lleva «Un portal de APRO» en la cabecera.
    """
    contenido = content_html
    if cta:
        contenido += _boton(cta[0], cta[1], margen="24px 0 0 0")
    return _correo(asunto="AproClick", previa=preheader, contenido=contenido)


# ---------------------------------------------------------------------------
# Correos de Cognito (trigger CustomMessage del stack `users`)
# ---------------------------------------------------------------------------
#: URL del conector MCP remoto (servicio `mcp`, dominio `aproclick-api.mediahuella.com`).
MCP_CONNECTOR_URL = "https://aproclick-api.mediahuella.com/mcp"

#: Marcadores que Cognito reemplaza; tienen que quedar literales en el HTML.
COGNITO_USERNAME = "{username}"
COGNITO_CODE = "{####}"


def cognito_invitacion(nombre: str | None, rol: str | None) -> tuple[str, str]:
    """Invitación con clave temporal (`CustomMessage_AdminCreateUser`).

    Devuelve ``(asunto, html)``. El HTML lleva ``{username}`` y ``{####}`` literales,
    que Cognito reemplaza por el correo y la clave temporal.
    """
    datos = _datos([
        ("Usuario", COGNITO_USERNAME),
        ("Clave temporal", f'<span style="font-family:{FUENTE_MONO};">{COGNITO_CODE}</span>'),
    ])
    vigencia = _p(
        "La clave temporal vence en 7 días. Al ingresar por primera vez te pediremos crear una clave propia.",
        margen="0",
        suave=True,
    )
    if (rol or "").upper() == "MCP":
        asunto = "Tu acceso al Conector IA de AproClick"
        url_mcp = (
            f'<span style="font-family:{FUENTE_MONO};font-size:13px;color:{MORADO_OSCURO};'
            f'word-break:break-all;">{MCP_CONNECTOR_URL}</span>'
        )
        contenido = (
            _antetitulo("Conector IA")
            + _titulo("Tu acceso", "al Conector IA")
            + _saludo(nombre)
            + _p(
                f"Te dimos acceso al {_b('Conector IA de AproClick')}: podrás consultar empresas, "
                "cotizaciones, pedidos y productos desde Claude, Cursor u otro asistente compatible "
                "con MCP, en modo solo lectura."
            )
            + datos
            + _subtitulo("Cómo conectarte")
            + _pasos([
                f"En tu asistente, agrega un conector MCP personalizado con esta URL:<br>{url_mcp}",
                "Se abrirá la página de AproClick: ingresa tu usuario y la clave temporal.",
                "Crea tu clave propia y listo.",
            ])
            + vigencia
        )
        return asunto, _correo(
            asunto=asunto,
            previa="Tu usuario y clave temporal para el Conector IA de AproClick.",
            contenido=contenido,
            pie=PIE_ACCESO,
        )
    asunto = "Tu acceso al panel de AproClick"
    contenido = (
        _antetitulo("Panel de administración")
        + _titulo("Tu acceso", "al panel")
        + _saludo(nombre)
        + _p(
            f"Te creamos una cuenta en el {_b('panel de administración de AproClick')}. "
            "Estos son tus datos para ingresar:"
        )
        + datos
        + _boton("Ingresar al panel", f"{ADMIN_PANEL_URL}/login", margen="0 0 24px 0")
        + vigencia
    )
    return asunto, _correo(
        asunto=asunto,
        previa="Tu usuario y clave temporal para el panel de AproClick.",
        contenido=contenido,
        pie=PIE_ACCESO,
    )


def cognito_restablecer_clave(email: str | None, origen: str | None) -> tuple[str, str]:
    """Código para restablecer la clave (`CustomMessage_ForgotPassword`).

    Devuelve ``(asunto, html)`` con ``{####}`` literal. Con ``origen == "mcp"`` el
    texto remite a la página del conector y no lleva botón al panel.
    """
    asunto = "Código para restablecer tu clave de AproClick"
    codigo = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:6px 0 22px 0;"><tr><td align="center">'
        f'<span style="display:inline-block;padding:14px 26px;border:1px dashed {MORADO};border-radius:10px;'
        f"background:{FONDO_CAJA};font-family:{FUENTE_MONO};font-size:26px;font-weight:700;letter-spacing:6px;"
        f'color:{TEXTO};">{COGNITO_CODE}</span></td></tr></table>'
    )
    aviso = _p(
        "El código vence en 1 hora. Si no pediste restablecer tu clave, ignora este correo: "
        "tu clave actual sigue funcionando.",
        margen="0",
        suave=True,
    )
    encabezado = _antetitulo("Seguridad de la cuenta") + _titulo("Restablece", "tu clave") + _saludo(None)
    if (origen or "").lower() == "mcp":
        contenido = (
            encabezado
            + _p(
                "Recibimos una solicitud para restablecer la clave de tu cuenta de AproClick. "
                f"Ingresa este código en la página del {_b('Conector IA')} que tienes abierta:"
            )
            + codigo
            + aviso
        )
    else:
        destino = f"{ADMIN_PANEL_URL}/forgot-password/confirm"
        if email:
            from urllib.parse import quote

            destino += f"?email={quote(email)}"
        contenido = (
            encabezado
            + _p(
                "Recibimos una solicitud para restablecer la clave de tu cuenta del panel de "
                "AproClick. Usa este código:"
            )
            + codigo
            + _boton("Restablecer mi clave", destino, margen="0 0 24px 0")
            + aviso
        )
    return asunto, _correo(
        asunto=asunto,
        previa="Tu código para restablecer la clave.",
        contenido=contenido,
        pie=PIE_ACCESO,
    )


def _enviar(to: list[str], subject: str, html: str) -> None:
    """Envía vía SES. Non-blocking: loguea el error si falla."""
    from_email = os.environ.get("SES_FROM_EMAIL", "")
    if not from_email or not to:
        logger.warning("SES_FROM_EMAIL no configurado o lista de destinatarios vacía")
        return
    try:
        _ses().send_email(
            Source=f"AproClick <{from_email}>" if "<" not in from_email else from_email,
            Destination={"ToAddresses": to},
            Message={
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {"Html": {"Data": html, "Charset": "UTF-8"}},
            },
        )
        logger.info("Email enviado", extra={"to": to, "subject": subject})
    except ClientError as e:
        logger.error("Error enviando email SES", extra={"error": str(e), "to": to})


# ---------------------------------------------------------------------------
# Alta de empresa
# ---------------------------------------------------------------------------
def notify_new_request(
    admin_emails: list[str],
    company_name: str,
    rut: str,
    contact_name: str,
    contact_email: str,
    request_id: str,
) -> None:
    """Notifica a los admins activos que llegó una nueva solicitud de empresa."""
    if not admin_emails:
        return
    asunto = f"Nueva empresa por revisar: {company_name}"
    contenido = (
        _antetitulo("Aviso interno · Empresas")
        + _titulo("Nueva solicitud", "de empresa", chico=True)
        + _p(
            f"{_b(company_name)} pidió acceso a AproClick y espera revisión. Hasta que la apruebes "
            "no ve su precio empresa ni puede comprar."
        )
        + _datos([
            ("Empresa", escape(company_name)),
            ("RUT", escape(rut)),
            ("Contacto", escape(contact_name)),
            ("Correo", _mailto(contact_email)),
            ("ID solicitud", _id_tecnico(request_id)),
        ])
        + _boton("Revisar solicitud", f"{ADMIN_PANEL_URL}/solicitudes-empresa")
    )
    html = _correo(
        asunto=asunto,
        previa=f"{company_name} ({rut}) pidió acceso a AproClick.",
        contenido=contenido,
        pie=PIE_ADMINS,
        aviso=("info", "Solicitud esperando revisión"),
    )
    _enviar(admin_emails, asunto, html)


def notify_approval(
    contact_email: str,
    contact_name: str,
    company_name: str,
    seller_name: str | None = None,
    credit_url: str | None = None,
) -> None:
    """Notifica al solicitante que su empresa fue aprobada.

    Con ``seller_name`` presenta al vendedor asignado; con ``credit_url`` (la
    empresa quedó al contado) agrega el bloque para solicitar Crédito Apro.
    """
    asunto = "Tu cuenta empresa en AproClick ya está activa"
    contenido = (
        _antetitulo("Cuenta empresa activa")
        + _titulo("Ya puedes comprar", "con tu precio empresa")
        + _saludo(contact_name)
        + _p(
            f"Validamos los datos de {_b(company_name)} y tu cuenta en AproClick quedó activa. "
            "Desde ahora ves tu precio empresa en cada producto y compras cuando lo necesites, "
            "siempre con factura.",
            margen="0 0 6px 0",
        )
        + _subtitulo("Cómo partir")
        + _pasos([
            "Inicia sesión con tu cuenta de empresa.",
            "Agrega productos al carro: elige talla y cantidad.",
            "Compra de inmediato o pide una cotización.",
        ])
        + _boton("Ir a AproClick", STORE_URL, margen="8px 0 26px 0")
    )
    vendedor = (seller_name or "").strip()
    con_credito = bool(credit_url and credit_url.startswith("https://"))
    if vendedor or con_credito:
        contenido += _separador()
    if vendedor:
        contenido += _p(
            f"{_b(f'Tu vendedor es {vendedor}.')} Sigue disponible para asesorarte y para compras especiales.",
            margen="22px 0 0 0",
        )
    if con_credito:
        contenido += _caja(
            "¿Quieres pagar con crédito?",
            _p(
                "Tu empresa parte con pago al contado. Completa la solicitud de Crédito Apro y te "
                "avisamos por correo cuando quede aprobada.",
                margen="0 0 16px 0",
            )
            + _boton("Solicitar crédito", credit_url, secundario=True),
        )
    html = _correo(
        asunto=asunto,
        previa=f"{company_name} ya puede comprar con su precio empresa.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)


def notify_rejection(
    contact_email: str,
    contact_name: str,
    company_name: str,
    reason: str | None,
) -> None:
    """Notifica al solicitante que su solicitud fue rechazada."""
    asunto = "Actualización sobre tu solicitud en AproClick"
    contenido = (
        _antetitulo("Solicitud de empresa")
        + _titulo("Revisamos", "tu solicitud")
        + _saludo(contact_name)
        + _p(
            f"Revisamos la solicitud de {_b(company_name)} y por ahora no pudimos aprobarla.",
            margen="0 0 4px 0",
        )
    )
    if reason and reason.strip():
        contenido += _caja("Motivo", _p(escape(reason.strip()), margen="0"), margen="14px 0 4px 0")
    contenido += _p(
        f"Si quieres enviarnos más antecedentes o tienes dudas, {_b('responde este correo')}. "
        "Tu vendedor de APRO también puede ayudarte con el registro.",
        margen="18px 0 0 0",
    )
    html = _correo(
        asunto=asunto,
        previa=f"Revisamos la solicitud de {company_name}.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)


# ---------------------------------------------------------------------------
# Cotizaciones y pagos
# ---------------------------------------------------------------------------
def notify_confirmacion_solicitud(
    contact_email: str,
    contact_name: str | None,
    company_name: str,
    quote_id: str,
    lines: list[dict],
) -> None:
    """Notifica al cliente que su solicitud de cotización fue recibida."""
    if not contact_email:
        return
    asunto = "Recibimos tu solicitud de cotización"
    encabezado = (
        f"padding:12px 0 8px 0;border-bottom:1px solid {MORADO_CLARO};font-family:{FUENTE_TITULO};"
        f"font-size:11px;line-height:1.7;font-weight:700;letter-spacing:1.2px;text-transform:uppercase;"
        f"color:{TEXTO_SUAVE};"
    )
    celda = f"border-bottom:1px solid {MORADO_CLARO};font-size:14px;line-height:1.45;color:{TEXTO};"
    filas = ""
    for ln in (lines or [])[:20]:
        titulo = str(ln.get("title") or ln.get("sku") or "-")
        cantidad = ln.get("quantity") or 1
        filas += (
            f'<tr><td valign="top" style="padding:10px 12px 10px 0;{celda}">{escape(titulo)}</td>'
            f'<td align="right" valign="top" width="70" style="padding:10px 0 10px 0;{celda}font-weight:700;">'
            f"{escape(str(cantidad))}</td></tr>"
        )
    productos = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{FONDO_CAJA}" '
        f'style="background:{FONDO_CAJA};border:1px solid {MORADO_CLARO};border-radius:10px;margin:6px 0 22px 0;">'
        '<tr><td style="padding:6px 20px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
        f'<tr><td style="{encabezado}">Producto</td><td align="right" width="70" style="{encabezado}">Cant.</td></tr>'
        f"{filas}"
        '<tr><td colspan="2" height="6" style="height:6px;font-size:0;line-height:0;">&nbsp;</td></tr>'
        "</table></td></tr></table>"
    )
    contenido = (
        _antetitulo("Cotización en preparación")
        + _titulo("Recibimos", "tu solicitud")
        + _saludo(contact_name)
        + _p(
            f"Recibimos la solicitud de cotización de {_b(company_name)}. Nuestro equipo la está "
            "revisando y te enviaremos por correo la cotización con tus precios."
        )
        + productos
        + _boton("Ver mis cotizaciones", STORE_ACCOUNT_URL, margen="0 0 24px 0")
        + _p(f"Si tienes dudas, {_b('responde este correo')} y te ayudamos.", margen="0", suave=True)
    )
    html = _correo(
        asunto=asunto,
        previa=f"Estamos preparando la cotización de {company_name}.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)


def notify_nueva_cotizacion(
    admin_emails: list[str],
    company_name: str,
    quote_id: str,
    line_count: int,
    contact_name: str | None = None,
    contact_email: str | None = None,
) -> None:
    """Notifica a SALES/admins que llegó una nueva solicitud de cotización."""
    if not admin_emails:
        return
    asunto = f"Cotización solicitada: {company_name} ({line_count} productos)"
    filas = [("Empresa", escape(company_name)), ("Productos", escape(str(line_count)))]
    if contact_name or contact_email:
        filas.append(("Contacto", escape(contact_name or "—")))
        filas.append(("Correo", _mailto(contact_email) if contact_email else "—"))
    filas.append(("ID cotización", _id_tecnico(quote_id)))
    contenido = (
        _antetitulo("Aviso interno · Cotizaciones")
        + _titulo("Cotización", "solicitada", chico=True)
        + _p(
            f"{_b(company_name)} pidió una cotización desde el carro. Si no se emite "
            "automáticamente, queda en el panel para trabajarla a mano."
        )
        + _datos(filas)
        + _boton("Revisar cotización", f"{ADMIN_PANEL_URL}/quotes/{quote_id}")
    )
    previa = (
        f"{contact_name} pidió cotizar desde el carro."
        if contact_name
        else f"{company_name} pidió cotizar desde el carro."
    )
    html = _correo(
        asunto=asunto,
        previa=previa,
        contenido=contenido,
        pie=PIE_EQUIPO,
        aviso=("info", "Nueva cotización en el panel"),
    )
    _enviar(admin_emails, asunto, html)


def notify_cotizacion_lista(
    contact_email: str,
    contact_name: str | None,
    company_name: str,
    folio: str,
    pdf_url: str,
    total: str | None = None,
) -> None:
    """Notifica al cliente que su cotización está lista, con link de descarga del PDF."""
    if not contact_email:
        return
    asunto = f"Tu cotización {folio} está lista para descargar"
    filas = [("Folio", escape(folio)), ("Empresa", escape(company_name))]
    if total:
        filas.append(("Total", escape(total)))
    contenido = (
        _antetitulo(f"Cotización {folio}")
        + _titulo("Tu cotización", "está lista")
        + _saludo(contact_name)
        + _p(
            f"Preparamos la cotización {_b(folio)} para {_b(company_name)}. "
            "Descárgala en PDF con el botón de abajo."
        )
        + _datos(filas)
        + _boton("Descargar cotización (PDF)", pdf_url, margen="0 0 24px 0")
        + _p(
            f"{_b(f'Cita el folio {folio} en tu orden de compra.')} La cotización tiene validez limitada.",
            margen="0 0 8px 0",
            suave=True,
        )
        + _p(
            "El enlace de descarga es personal de esta cotización: no lo reenvíes fuera de tu empresa.",
            margen="0",
            suave=True,
        )
    )
    html = _correo(
        asunto=asunto,
        previa=f"Descarga el PDF de la cotización de {company_name}.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)


def notify_comentario_cotizacion(
    contact_email: str,
    contact_name: str | None,
    company_name: str,
    folio: str | None,
    message: str,
    author_name: str | None = None,
    pdf_url: str | None = None,
) -> None:
    """Envía al cliente el comentario que el equipo escribió en su cotización."""
    if not contact_email or not (message or "").strip():
        return
    ref = f"cotización {folio}" if folio else "cotización"
    asunto = f"Comentario sobre tu {ref}"
    texto = "<br>".join(escape(linea) for linea in message.strip().splitlines())
    autor = (author_name or "").strip()
    contenido = (
        _antetitulo(f"Cotización {folio}" if folio else "Tu cotización")
        + _titulo("Tenemos un comentario", "sobre tu cotización")
        + _saludo(contact_name)
        + _p(
            f"{_b(autor) if autor else 'El equipo de Apro Click'} dejó este comentario "
            f"sobre la {escape(ref)} de {_b(company_name)}:"
        )
        + _caja("Comentario", _p(texto, margen="0"), margen="6px 0 24px 0")
        + (
            _boton("Ver cotización (PDF)", pdf_url, margen="0 0 24px 0")
            if pdf_url
            else ""
        )
        + _p(
            "Si tienes dudas, responde a tu vendedor o escríbenos por el chat de la tienda.",
            margen="0",
            suave=True,
        )
    )
    html = _correo(
        asunto=asunto,
        previa=f"Comentario sobre la {ref} de {company_name}.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)


def notify_comentario_interno_cotizacion(
    staff_emails: list[str],
    company_name: str,
    folio: str | None,
    quote_id: str,
    message: str,
    author_name: str | None = None,
) -> None:
    """Avisa al equipo que alguien dejó un comentario en la línea de tiempo de una cotización."""
    if not staff_emails or not (message or "").strip():
        return
    ref = f"cotización {folio}" if folio else "cotización"
    autor = (author_name or "").strip() or "Alguien del equipo"
    asunto = f"Nuevo comentario en la {ref}: {company_name}"
    texto = "<br>".join(escape(linea) for linea in message.strip().splitlines())
    filas = [("Empresa", escape(company_name))]
    if folio:
        filas.append(("Folio", escape(folio)))
    filas.append(("Comentó", escape(autor)))
    contenido = (
        _antetitulo("Aviso interno · Cotizaciones")
        + _titulo("Nuevo", "comentario", chico=True)
        + _p(f"{_b(autor)} dejó un comentario en la {escape(ref)} de {_b(company_name)}:")
        + _caja("Comentario", _p(texto, margen="0"), margen="6px 0 24px 0")
        + _datos(filas)
        + _boton("Ver la cotización", f"{ADMIN_PANEL_URL}/quotes/{quote_id}")
    )
    html = _correo(
        asunto=asunto,
        previa=f"{autor} comentó la {ref} de {company_name}.",
        contenido=contenido,
        pie=PIE_EQUIPO,
        aviso=("info", "Comentario en la línea de tiempo"),
    )
    _enviar(staff_emails, asunto, html)


def notify_cotizacion_apro_ia_estado(
    admin_emails: list[str],
    company_name: str,
    folio: str,
    quote_id: str,
    event: str,
    status: str,
) -> None:
    """Notifica a SALES/admins que APRO IA autorizó o rechazó una cotización."""
    if not admin_emails:
        return
    aprobada = event == "quotation.approved"
    resultado = "autorizada" if aprobada else "rechazada"
    asunto = f"Cotización {folio} {resultado} en APRO IA: {company_name}"
    contenido = (
        _antetitulo("Aviso interno · Cotizaciones")
        + _titulo("Cotización", resultado, chico=True)
        + _p(
            f"El Gerente Comercial {_b('autorizó' if aprobada else 'rechazó')} la cotización de "
            f"{_b(company_name)} en el DMS de APRO IA."
        )
        + _datos([
            ("Empresa", escape(company_name)),
            ("Folio", escape(folio)),
            ("Estado APRO IA", _estado(status or resultado.capitalize(), "ok" if aprobada else "error")),
        ])
        + _boton("Revisar en el panel", f"{ADMIN_PANEL_URL}/quotes/{quote_id}")
    )
    html = _correo(
        asunto=asunto,
        previa=f"El Gerente Comercial la {'autorizó' if aprobada else 'rechazó'} en el DMS de APRO IA.",
        contenido=contenido,
        pie=PIE_EQUIPO,
        aviso=(
            ("ok", "Autorizada por el Gerente Comercial")
            if aprobada
            else ("error", "Rechazada por el Gerente Comercial")
        ),
    )
    _enviar(admin_emails, asunto, html)


def notify_comprobante_transferencia(
    staff_emails: list[str],
    company_name: str,
    order_name: str,
    order_id: str,
    file_name: str,
    total: str | None = None,
    uploaded_by: str | None = None,
) -> None:
    """Avisa al equipo de un comprobante de transferencia nuevo.

    ``uploaded_by``: usuario del panel que lo subió; ``None`` = el cliente.

    No lleva el link directo al archivo: se abre sin sesión y un correo se
    reenvía. El botón lleva al pedido en el panel, donde está el comprobante.
    """
    if not staff_emails:
        return
    asunto = f"Comprobante de transferencia: pedido {order_name} de {company_name}"
    filas = [("Empresa", escape(company_name)), ("Pedido", escape(order_name))]
    if total:
        filas.append(("Total", escape(total)))
    filas += [
        ("Archivo", escape(file_name)),
        ("Estado", _estado("Por validar", "pendiente")),
    ]
    contenido = (
        _antetitulo("Aviso interno · Pagos")
        + _titulo("Comprobante", "recibido", chico=True)
        + _p(
            f"{_b(uploaded_by or company_name)} subió el comprobante de transferencia "
            f"del pedido {_b(order_name)}"
            + (f" de {_b(company_name)}" if uploaded_by else "")
            + f". El pedido sigue {_b('pendiente de pago')} hasta que se "
            "valide la transferencia."
        )
        + _datos(filas)
        + _boton("Ver el comprobante en el panel", f"{ADMIN_PANEL_URL}/orders/{order_id}")
    )
    html = _correo(
        asunto=asunto,
        previa=f"{uploaded_by or company_name} subió el comprobante del pedido {order_name}.",
        contenido=contenido,
        pie=PIE_EQUIPO,
        aviso=("info", "Transferencia por validar"),
    )
    _enviar(staff_emails, asunto, html)


def notify_transferencia_estado(
    admin_emails: list[str],
    company_name: str,
    folio: str,
    quote_id: str,
    transfer_folio: str,
    estado: str,
    status: str,
    payment_method: str = "transferencia",
) -> None:
    """Notifica a SALES/admins el resultado de un pago reportado por APRO IA.

    Sirve a los dos medios que confirma el DMS: ``transferencia`` y
    ``credito``. El flujo es el mismo; solo cambian los textos.
    """
    if not admin_emails:
        return
    aprobada = estado == "APROBADA"
    credito = payment_method == "credito"
    folio_pago = (transfer_folio or "").strip()
    if credito:
        etiqueta_folio = "Folio crédito"
        if aprobada:
            asunto = f"Pago con crédito aprobado: {folio} quedó pagado"
            previa = f"{company_name} · APRO IA aprobó el pago con crédito {folio_pago}".rstrip() + "."
            titulo = ("Pago con crédito", "aprobado")
            aviso = ("ok", "Pago con crédito aprobado por APRO IA")
            detalle = (
                f"APRO IA aprobó el pago con crédito de {_b(company_name)}. El pedido quedó marcado "
                f"como {_b('pagado')} en Shopify, etiquetado como crédito."
            )
        else:
            asunto = f"Pago con crédito no aprobado: {folio} sigue pendiente de pago"
            previa = f"{company_name} · Hay que hacer seguimiento al pedido."
            titulo = ("Pago con crédito", "no aprobado")
            aviso = ("error", "Pago no aprobado: requiere seguimiento")
            detalle = (
                f"APRO IA no aprobó el pago con crédito de {_b(company_name)}. El pedido en Shopify "
                f"{_b('no se anuló')}: sigue abierto y pendiente de pago, con la etiqueta "
                f"{_codigo('credito-rechazado')}."
            )
    else:
        etiqueta_folio = "Folio transferencia"
        if aprobada:
            asunto = f"Transferencia recibida: {folio} quedó pagado"
            previa = f"{company_name} · APRO IA confirmó la transferencia {folio_pago}".rstrip() + "."
            titulo = ("Transferencia", "recibida")
            aviso = ("ok", "Pago confirmado por APRO IA")
            detalle = (
                f"APRO IA confirmó la transferencia de {_b(company_name)}. El pedido quedó marcado "
                f"como {_b('pagado')} en Shopify, con la etiqueta {_codigo('transferencia')}."
            )
        else:
            asunto = f"Transferencia no aprobada: {folio} sigue pendiente de pago"
            previa = f"{company_name} · Hay que hacer seguimiento al pedido."
            titulo = ("Transferencia", "no aprobada")
            aviso = ("error", "Pago no aprobado: requiere seguimiento")
            detalle = (
                f"APRO IA no aprobó la transferencia de {_b(company_name)}. El pedido en Shopify "
                f"{_b('no se anuló')}: sigue abierto y pendiente de pago, con la etiqueta "
                f"{_codigo('transferencia-rechazada')}."
            )
    contenido = (
        _antetitulo("Aviso interno · Pagos")
        + _titulo(*titulo, chico=True)
        + _p(detalle)
        + _datos([
            ("Empresa", escape(company_name)),
            ("Cotización", escape(folio)),
            (etiqueta_folio, escape(folio_pago or "—")),
            ("Estado APRO IA", _estado(status, "ok" if aprobada else "error")),
        ])
    )
    if not aprobada:
        contenido += _p(
            f"{_b('Qué hacer:')} la cotización quedó en «Pago rechazado» en el panel. Haz seguimiento "
            "con el cliente o anúlala a mano si no vuelve a pagar.",
            margen="0 0 20px 0",
        )
    contenido += _boton("Revisar en el panel", f"{ADMIN_PANEL_URL}/quotes/{quote_id}")
    html = _correo(asunto=asunto, previa=previa, contenido=contenido, pie=PIE_EQUIPO, aviso=aviso)
    _enviar(admin_emails, asunto, html)


def notify_pago_credito_cliente(
    contact_email: str,
    contact_name: str | None,
    company_name: str,
    order_name: str,
    aprobado: bool,
    total: str | None = None,
) -> None:
    """Avisa al cliente si APRO aprobó o rechazó el pago con Crédito Apro de su pedido.

    No incluye el estado interno del DMS (``Descartada``, ``En papelera``…):
    son estados de back-office que no le dicen nada al cliente.
    """
    if not contact_email:
        return
    if aprobado:
        asunto = f"Pago aprobado: tu pedido {order_name} ya está en preparación"
        previa = f"El pago con Crédito Apro de {company_name} quedó aprobado."
        acento = "fue aprobado"
        detalle = (
            f"Aprobamos el pago con Crédito Apro del pedido {_b(order_name)} de {_b(company_name)}. "
            "Ya quedó pagado y lo estamos preparando para el despacho. Te avisaremos cuando salga."
        )
        estado = _estado("Pagado", "ok")
    else:
        asunto = f"No pudimos aprobar el pago con crédito de tu pedido {order_name}"
        previa = "Tu pedido sigue registrado y queda pendiente de pago."
        acento = "no fue aprobado"
        detalle = (
            f"No pudimos aprobar el pago con Crédito Apro del pedido {_b(order_name)} de "
            f"{_b(company_name)}. El pedido {_b('no se anuló')}: sigue registrado y queda pendiente de pago."
        )
        estado = _estado("Pendiente de pago", "pendiente")
    filas = [("Pedido", escape(order_name))]
    if total:
        filas.append(("Total", escape(total)))
    filas += [("Medio de pago", "Crédito Apro"), ("Estado", estado)]
    contenido = (
        _antetitulo(f"Pedido {order_name}")
        + _titulo("Tu pago con crédito", acento)
        + _saludo(contact_name)
        + _p(detalle)
        + _datos(filas)
    )
    if not aprobado:
        contenido += _p(f"{_b('Para regularizarlo,')} escríbele a tu vendedor de APRO.", margen="0 0 20px 0")
    contenido += _boton("Ver mis pedidos", STORE_ACCOUNT_URL)
    html = _correo(asunto=asunto, previa=previa, contenido=contenido)
    _enviar([contact_email], asunto, html)


# ---------------------------------------------------------------------------
# Crédito Apro
# ---------------------------------------------------------------------------
#: Tienda con UTM propia, para separar en Shopify Analytics las visitas que
#: llegan desde este aviso de las de la campaña masiva (``credito-apro-activo``).
STORE_CREDITO_APROBADO_URL = (
    "https://www.aproclick.cl/?utm_source=email&utm_medium=email&utm_campaign=credito-aprobado"
)


def notify_credito_aprobado(
    contact_email: str,
    contact_name: str | None,
    company_name: str,
) -> None:
    """Avisa al cliente que APRO aprobó el crédito de su empresa.

    Sale cuando la empresa pasa de ``DIRECT`` a ``CREDIT`` (webhook de estado
    de crédito o corrida diaria de ``creditSync``): desde ese momento el
    checkout ya le muestra «Crédito Apro».
    """
    if not contact_email:
        return
    asunto = "Tu Crédito Apro ya está aprobado"
    contenido = (
        _antetitulo("Crédito Apro")
        + _titulo("Tu crédito", "fue aprobado")
        + _saludo(contact_name)
        + _p(
            f"Aprobamos el Crédito Apro de {_b(company_name)}. Desde ahora puedes pagar tus pedidos "
            "en AproClick con ese medio de pago, directo en el checkout.",
            margen="0 0 6px 0",
        )
        + _subtitulo("Cómo usarlo")
        + _pasos([
            "Inicia sesión en AproClick con tu cuenta de empresa.",
            "Agrega al carro los productos que necesitas.",
            "En el checkout, elige «Crédito Apro» como medio de pago.",
        ])
        + _boton("Comprar en AproClick", STORE_CREDITO_APROBADO_URL, margen="8px 0 24px 0")
        + _p(
            "Las condiciones de tu crédito son las acordadas con APRO. Si tienes dudas, "
            "escríbele a tu vendedor.",
            margen="0",
            suave=True,
        )
    )
    html = _correo(
        asunto=asunto,
        previa=f"{company_name} ya puede pagar sus pedidos con Crédito Apro.",
        contenido=contenido,
    )
    _enviar([contact_email], asunto, html)
