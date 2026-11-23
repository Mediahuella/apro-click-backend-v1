"""Páginas del inicio de sesión del conector MCP, con la gráfica de los correos de
Apro Click (mismos colores, logos y tarjeta que ``shared/notifications/ses_email.py``).

Pantallas (todas conservan ``req``, la solicitud OAuth pendiente):
  - ``login``: correo y clave.
  - ``clave_nueva``: reemplazar la clave temporal (primer ingreso).
  - ``olvido``: pedir el código para restablecer la clave.
  - ``codigo``: ingresar el código y la clave nueva.
  - ``mensaje``: error sin formulario (p. ej. solicitud expirada).
"""
from __future__ import annotations

from html import escape

try:  # Mismos tokens que los correos (shared/ se sincroniza en cada servicio).
    from notifications.ses_email import (
        BG_CARD,
        BG_PAGE,
        BORDER,
        BRAND_BUTTON,
        BRAND_DARK,
        BRAND_PRIMARY,
        LOGO_APRO_URL,
        LOGO_URL,
        TEXT_BODY,
        TEXT_MUTED,
    )
except ImportError:  # pragma: no cover - tests sin shared/
    LOGO_URL = "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_AProClick-Black_48.png?v=1778514883"
    LOGO_APRO_URL = "https://cdn.shopify.com/s/files/1/0940/5399/0584/files/Logo_Apro_email.png?v=1790600979"
    BRAND_PRIMARY, BRAND_BUTTON, BRAND_DARK = "#0B5FFF", "#AC71C7", "#0A1A2F"
    BG_PAGE, BG_CARD, TEXT_BODY, TEXT_MUTED, BORDER = "#F4F6FB", "#FFFFFF", "#2B3445", "#6B7280", "#E5E7EB"

from services.usuarios import REQUISITOS_CLAVE

_CSS = f"""
:root {{ --page:{BG_PAGE}; --card:{BG_CARD}; --text:{TEXT_BODY}; --muted:{TEXT_MUTED}; --border:{BORDER};
        --button:{BRAND_BUTTON}; --link:{BRAND_PRIMARY}; --dark:{BRAND_DARK}; --error:#b42318; --ok:#1a7f37;
        --error-bg:#fef3f2; --ok-bg:#ecfdf3; --input:#ffffff; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; min-height:100vh; background:var(--page); color:var(--text);
       font:15px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;
       display:flex; align-items:center; justify-content:center; padding:32px 16px; }}
main {{ width:100%; max-width:440px; background:var(--card); border:1px solid var(--border);
       border-radius:14px; overflow:hidden; }}
.cabecera {{ text-align:center; padding:28px 24px 4px; }}
.cabecera img {{ height:36px; width:auto; }}
.cuerpo {{ padding:8px 32px 24px; }}
h1 {{ font-size:20px; line-height:1.3; margin:12px 0 6px; color:var(--dark); text-align:center; }}
.sub {{ color:var(--muted); margin:0 0 20px; text-align:center; font-size:14px; }}
label {{ display:block; font-size:13px; font-weight:600; margin:14px 0 6px; color:var(--dark); }}
input {{ width:100%; padding:11px 12px; border:1px solid var(--border); border-radius:8px;
        background:var(--input); color:var(--text); font:inherit; }}
input:focus {{ outline:2px solid var(--button); outline-offset:1px; border-color:transparent; }}
button {{ width:100%; margin-top:22px; padding:14px 28px; border:0; border-radius:8px; background:var(--button);
         color:#fff; font:inherit; font-weight:600; cursor:pointer; }}
button:hover {{ filter:brightness(.95); }}
.aviso {{ border-radius:8px; padding:10px 12px; font-size:14px; margin:0 0 6px; }}
.aviso.error {{ color:var(--error); background:var(--error-bg); }}
.aviso.ok {{ color:var(--ok); background:var(--ok-bg); }}
.ayuda {{ color:var(--muted); font-size:12.5px; margin:6px 0 0; }}
.enlaces {{ text-align:center; margin-top:16px; font-size:14px; }}
a {{ color:var(--link); text-decoration:none; }}
a:hover {{ text-decoration:underline; }}
.pie {{ border-top:1px solid var(--border); padding:18px 32px 22px; text-align:center; font-size:12px; color:var(--muted); }}
.pie img {{ display:block; width:84px; height:18px; margin:6px auto 0; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --page:#0d1117; --card:#161b22; --text:#e6edf3; --muted:#9aa4b2; --border:#30363d; --dark:#f0f3f6;
          --link:#7ea2ff; --error:#ff8a80; --ok:#7ee2a8; --error-bg:#3b1d1d; --ok-bg:#12301f; --input:#0d1117; }}
  .cabecera img {{ background:#fff; border-radius:8px; padding:6px 10px; height:48px; }}
  .pie img {{ background:#fff; border-radius:4px; padding:2px 4px; width:92px; height:22px; }}
}}
"""


def _pagina(titulo: str, contenido: str) -> str:
    return f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{escape(titulo)} · Apro Click</title>
<style>{_CSS}</style>
</head>
<body>
<main>
  <div class="cabecera"><img src="{LOGO_URL}" alt="Apro Click"></div>
  <div class="cuerpo">{contenido}</div>
  <div class="pie">Un portal de:<img src="{LOGO_APRO_URL}" alt="APRO"></div>
</main>
</body>
</html>"""


def _aviso(error: str | None, ok: str | None = None) -> str:
    if error:
        return f'<p class="aviso error" role="alert">{escape(error)}</p>'
    if ok:
        return f'<p class="aviso ok" role="status">{escape(ok)}</p>'
    return ""


def _ocultos(**campos: str) -> str:
    return "".join(f'<input type="hidden" name="{k}" value="{escape(v)}">' for k, v in campos.items())


def pagina_login(*, solicitud: str, cliente: str, email: str = "", error: str | None = None,
                 ok: str | None = None) -> str:
    contenido = f"""
<h1>Conector IA de Apro Click</h1>
<p class="sub"><strong>{escape(cliente)}</strong> quiere consultar los datos de Apro Click y de la tienda en modo solo lectura.</p>
{_aviso(error, ok)}
<form method="post" action="login">
  {_ocultos(req=solicitud, accion="login")}
  <label for="email">Correo</label>
  <input id="email" name="email" type="email" autocomplete="username" required value="{escape(email)}" autofocus>
  <label for="password">Clave</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Iniciar sesión y autorizar</button>
</form>
<p class="enlaces"><a href="login?req={escape(solicitud)}&amp;paso=olvido">¿Olvidaste tu clave?</a></p>
"""
    return _pagina("Iniciar sesión", contenido)


def pagina_clave_nueva(*, solicitud: str, email: str, session: str, error: str | None = None) -> str:
    contenido = f"""
<h1>Crea tu clave</h1>
<p class="sub">Es tu primer ingreso: reemplaza la clave temporal del correo de bienvenida por una propia.</p>
{_aviso(error)}
<form method="post" action="login">
  {_ocultos(req=solicitud, accion="clave_nueva", email=email, session=session)}
  <label for="password">Clave nueva</label>
  <input id="password" name="password" type="password" autocomplete="new-password" required minlength="8" autofocus>
  <label for="confirmacion">Repite la clave</label>
  <input id="confirmacion" name="confirmacion" type="password" autocomplete="new-password" required minlength="8">
  <p class="ayuda">{escape(REQUISITOS_CLAVE)}</p>
  <button type="submit">Guardar clave y continuar</button>
</form>
"""
    return _pagina("Crea tu clave", contenido)


def pagina_olvido(*, solicitud: str, email: str = "", error: str | None = None) -> str:
    contenido = f"""
<h1>Restablecer clave</h1>
<p class="sub">Te enviaremos un código a tu correo para crear una clave nueva.</p>
{_aviso(error)}
<form method="post" action="login">
  {_ocultos(req=solicitud, accion="olvido")}
  <label for="email">Correo</label>
  <input id="email" name="email" type="email" autocomplete="username" required value="{escape(email)}" autofocus>
  <button type="submit">Enviar código</button>
</form>
<p class="enlaces"><a href="login?req={escape(solicitud)}">Volver a iniciar sesión</a></p>
"""
    return _pagina("Restablecer clave", contenido)


def pagina_codigo(*, solicitud: str, email: str, error: str | None = None) -> str:
    contenido = f"""
<h1>Ingresa el código</h1>
<p class="sub">Si <strong>{escape(email)}</strong> tiene una cuenta, le enviamos un código. Revisa también la carpeta de spam.</p>
{_aviso(error)}
<form method="post" action="login">
  {_ocultos(req=solicitud, accion="codigo", email=email)}
  <label for="codigo">Código</label>
  <input id="codigo" name="codigo" inputmode="numeric" autocomplete="one-time-code" required autofocus>
  <label for="password">Clave nueva</label>
  <input id="password" name="password" type="password" autocomplete="new-password" required minlength="8">
  <label for="confirmacion">Repite la clave</label>
  <input id="confirmacion" name="confirmacion" type="password" autocomplete="new-password" required minlength="8">
  <p class="ayuda">{escape(REQUISITOS_CLAVE)}</p>
  <button type="submit">Guardar clave nueva</button>
</form>
<p class="enlaces"><a href="login?req={escape(solicitud)}&amp;paso=olvido">Pedir otro código</a></p>
"""
    return _pagina("Ingresa el código", contenido)


def pagina_mensaje(titulo: str, mensaje: str) -> str:
    return _pagina(titulo, f'<h1>{escape(titulo)}</h1><p class="sub">{escape(mensaje)}</p>')
