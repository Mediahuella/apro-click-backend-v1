"""Autenticación del webhook de Vambee IA (``POST /api/v1/quotes/webhooks/vambee``).

Dos capas:

- ``require_vambee_webhook_key``: header ``x-api-key`` = ``VAMBEE_WEBHOOK_API_KEY``.
  Falla cerrada: sin la variable configurada el webhook rechaza todo (igual que
  APRO IA), así el endpoint queda desplegado pero apagado hasta tener la clave.
- ``verify_vambee_session``: firma de la sesión del cliente logueado. El chat de
  Vambee lee el id del cliente desde la página, así que por sí solo se puede
  falsificar. El app embed ``apro-click.vambee-session.liquid`` publica
  ``window.aproClickSession = {customer_id, company_id, ts, sig}`` con
  ``sig = HMAC-SHA256(VAMBEE_SESSION_SECRET, "<customer_id>:<company_id>:<ts>")``
  calculado por Liquid en el servidor de Shopify; Vambee la reenvía tal cual.
  Con ``VAMBEE_SESSION_SECRET`` configurada la firma es **obligatoria**; sin
  ella se acepta el ``customer_id`` sin firmar (queda un warning en el log).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time

#: Vigencia de la firma. La página la genera al cargar; una conversación de
#: chat larga no debe quedar fuera, por eso es generosa.
DEFAULT_MAX_AGE_SECONDS = 24 * 60 * 60
#: Tolerancia a relojes desfasados (firma «del futuro»).
CLOCK_SKEW_SECONDS = 5 * 60


def _get_header(headers: dict[str, str] | None, name: str) -> str | None:
    lname = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == lname:
            return v
    return None


def require_vambee_webhook_key(headers: dict[str, str] | None) -> None:
    expected = (os.environ.get("VAMBEE_WEBHOOK_API_KEY") or "").strip()
    if not expected:
        raise PermissionError("VAMBEE_WEBHOOK_API_KEY no está configurado")
    got = (_get_header(headers, "x-api-key") or "").strip()
    if not got or not hmac.compare_digest(got, expected):
        raise PermissionError("API key inválida o ausente (use header x-api-key)")


def session_secret() -> str:
    return (os.environ.get("VAMBEE_SESSION_SECRET") or "").strip()


def session_signature_required() -> bool:
    return bool(session_secret())


def _max_age() -> int:
    try:
        return int(os.environ.get("VAMBEE_SESSION_MAX_AGE_SECONDS") or DEFAULT_MAX_AGE_SECONDS)
    except ValueError:
        return DEFAULT_MAX_AGE_SECONDS


def sign_vambee_session(customer_id: str, company_id: str, ts: int | str) -> str:
    """Misma firma que calcula el app embed con el filtro Liquid ``hmac_sha256``."""
    secret = session_secret()
    if not secret:
        return ""
    message = f"{customer_id}:{company_id}:{ts}"
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_vambee_session(
    customer_id: str,
    company_id: str,
    ts: object,
    sig: object,
    *,
    now: float | None = None,
) -> None:
    """Valida la firma de la sesión. Lanza ``PermissionError`` si no sirve.

    ``customer_id`` y ``company_id`` deben venir **numéricos** (como los entrega
    Liquid); ``company_id`` vacío si el cliente no tiene empresa en la sesión.
    """
    if not session_signature_required():
        return
    sig_s = str(sig or "").strip().lower()
    if not sig_s:
        raise PermissionError("Falta la firma de la sesión (session_sig)")
    try:
        ts_i = int(str(ts).strip())
    except (TypeError, ValueError) as e:
        raise PermissionError("session_ts inválido") from e
    current = time.time() if now is None else now
    if ts_i > current + CLOCK_SKEW_SECONDS or current - ts_i > _max_age():
        raise PermissionError("La sesión firmada venció; recarga la página de la tienda")
    expected = sign_vambee_session(customer_id, company_id, ts_i)
    if not hmac.compare_digest(expected, sig_s):
        raise PermissionError("Firma de sesión inválida")
