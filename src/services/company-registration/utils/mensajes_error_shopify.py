"""Traduce los errores de Shopify al aprobar una solicitud a mensajes para el panel.

Shopify responde con ``userErrors`` técnicos (``Phone is invalid — code=INVALID —
field=['input','companyContact','phone']``). Quien aprueba solicitudes en el panel
necesita saber qué dato falló y qué hacer; el detalle técnico queda solo en el log
de CloudWatch (``Fallo Shopify B2B aprobando solicitud …``).
"""

from __future__ import annotations

from typing import Any

from utils.shopify_customers import ShopifyAPIError, es_error_customer_ya_asociado

_PIE_SOPORTE = (
    "Si necesitas corregir el dato de la solicitud, avisa al equipo técnico "
    "indicando el nombre de la empresa."
)


def _user_errors(exc: ShopifyAPIError) -> list[dict[str, Any]]:
    """Junta los ``userErrors`` del payload, estén en la raíz o anidados por mutación."""
    p = exc.payload
    if not isinstance(p, dict):
        return []
    out: list[dict[str, Any]] = []
    for item in p.get("userErrors") or []:
        if isinstance(item, dict):
            out.append(item)
    for key in ("companyCreate", "companyAssignCustomerAsContact"):
        nested = p.get(key)
        if isinstance(nested, dict):
            out.extend(i for i in nested.get("userErrors") or [] if isinstance(i, dict))
    return out


def _campo(err: dict[str, Any]) -> list[str]:
    return [str(f).lower() for f in (err.get("field") or [])]


def _es_rechazo_por_tomado(err: dict[str, Any]) -> bool:
    code = (err.get("code") or "").upper()
    msg = (err.get("message") or "").lower()
    return code == "TAKEN" or "already been taken" in msg


def _mensaje_para(
    err: dict[str, Any],
    *,
    contact_email: str,
    contact_phone: str | None,
) -> str | None:
    """Mensaje para un ``userError`` reconocido, o ``None`` si no se reconoce."""
    campo = _campo(err)
    texto = " ".join(campo)
    en_contacto = "companycontact" in texto or "customer" in texto
    en_sucursal = "companylocation" in texto or "shippingaddress" in texto

    if "phone" in campo:
        numero = f" ({contact_phone})" if contact_phone else ""
        if _es_rechazo_por_tomado(err):
            return (
                f"El teléfono del contacto{numero} ya lo tiene otro cliente en Shopify. "
                "Pide al cliente otro número de contacto."
            )
        donde = "de la sucursal" if en_sucursal and not en_contacto else "del contacto"
        return (
            f"Shopify no acepta el teléfono {donde}{numero}: no lo reconoce como un "
            "número válido en Chile. Confirma el número con el cliente; un celular "
            "chileno tiene 9 dígitos y empieza con 9 (por ejemplo, +56 9 8765 4321)."
        )

    if "email" in campo:
        if _es_rechazo_por_tomado(err):
            return (
                f"El email del contacto ({contact_email}) ya lo usa otro cliente en "
                "Shopify. Pide al cliente otro email."
            )
        return (
            f"Shopify no acepta el email del contacto ({contact_email}). "
            "Confirma el email con el cliente."
        )

    if en_sucursal or any(c in campo for c in ("address1", "address2", "city", "zip", "zonecode", "countrycode")):
        if "zip" in campo:
            return "Shopify no acepta el código postal de la dirección de despacho. Confirma la dirección con el cliente."
        if "zonecode" in campo:
            return "Shopify no acepta la región de la dirección de despacho. Confirma la dirección con el cliente."
        if "city" in campo:
            return "Shopify no acepta la comuna de la dirección de despacho. Confirma la dirección con el cliente."
        return "Shopify no acepta la dirección de despacho de la solicitud. Confirma la dirección con el cliente."

    if "externalid" in campo and _es_rechazo_por_tomado(err):
        return (
            "Esta solicitud ya creó una empresa en Shopify en un intento anterior. "
            "Espera un minuto y vuelve a aprobarla; si se repite, avisa al equipo técnico."
        )

    if "name" in campo and "company" in campo:
        return "Shopify no acepta el nombre de la empresa. Revisa la razón social de la solicitud."

    return None


def mensaje_error_aprobacion(
    exc: ShopifyAPIError,
    *,
    company_name: str,
    contact_email: str,
    contact_phone: str | None,
) -> str:
    """Mensaje en lenguaje simple para el panel cuando Shopify rechaza la aprobación."""
    if es_error_customer_ya_asociado(exc):
        return (
            f"El email del contacto ({contact_email}) ya es contacto de otra empresa en "
            "Shopify, y cada cliente puede pertenecer a una sola empresa. Pide al "
            "cliente otro email, o quita ese contacto de la empresa anterior en "
            "Shopify y vuelve a aprobar."
        )

    if exc.status in (401, 403):
        return (
            "La aplicación perdió el acceso a Shopify (la conexión venció o le falta un "
            "permiso), así que no se pudo crear la empresa. Avisa al equipo técnico."
        )
    if exc.status == 429 or exc.status >= 500:
        return (
            "Shopify no respondió a tiempo y la empresa no se creó. "
            "Espera unos minutos y vuelve a aprobar la solicitud."
        )

    mensajes: list[str] = []
    for err in _user_errors(exc):
        msg = _mensaje_para(err, contact_email=contact_email, contact_phone=contact_phone)
        if msg and msg not in mensajes:
            mensajes.append(msg)

    if mensajes:
        return " ".join(mensajes) + " " + _PIE_SOPORTE

    return (
        f"Shopify no permitió crear la empresa «{company_name}», por eso la solicitud "
        "sigue pendiente. Vuelve a intentarlo en unos minutos; si se repite, avisa al "
        "equipo técnico indicando el nombre de la empresa."
    )
