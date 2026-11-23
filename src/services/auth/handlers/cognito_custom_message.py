"""Trigger CustomMessage del User Pool de Cognito: correos con la gráfica de Apro Click.

El pool vive en el stack ``users`` y apunta a esta Lambda por nombre
(``LambdaConfig.CustomMessage``); está en el stack ``auth`` para no crear una
dependencia circular (todas las funciones de ``users`` reciben el ID del pool).

- ``CustomMessage_AdminCreateUser``: invitación con usuario y clave temporal. Con
  ``clientMetadata.role == "MCP"`` explica cómo conectar el Conector IA.
- ``CustomMessage_ForgotPassword``: código para restablecer la clave. Con
  ``clientMetadata.origen == "mcp"`` remite a la página del conector.
- Cualquier otro trigger, o un error al armar el HTML, devuelve el evento sin
  cambios y Cognito usa su mensaje por defecto: nunca se bloquea un alta.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))
for _shared in (Path("/var/task/shared"), service_root / "shared"):
    if _shared.exists() and (_shared / "notifications").exists():
        if str(_shared) not in sys.path:
            sys.path.insert(0, str(_shared))
        break

from notifications.ses_email import cognito_invitacion, cognito_restablecer_clave  # noqa: E402

logger = logging.getLogger()
logger.setLevel(logging.INFO)

#: Cognito rechaza mensajes de más de 20.000 caracteres.
_LIMITE = 20_000


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    trigger = event.get("triggerSource", "")
    request = event.get("request") or {}
    atributos = request.get("userAttributes") or {}
    metadata = request.get("clientMetadata") or {}
    try:
        if trigger == "CustomMessage_AdminCreateUser":
            asunto, html = cognito_invitacion(atributos.get("given_name"), metadata.get("role"))
        elif trigger == "CustomMessage_ForgotPassword":
            asunto, html = cognito_restablecer_clave(atributos.get("email"), metadata.get("origen"))
        else:
            return event
        if len(html) > _LIMITE or "{####}" not in html:
            logger.error("CustomMessage inválido trigger=%s largo=%s", trigger, len(html))
            return event
        event.setdefault("response", {})
        event["response"]["emailSubject"] = asunto
        event["response"]["emailMessage"] = html
        logger.info("CustomMessage trigger=%s rol=%s origen=%s", trigger, metadata.get("role"), metadata.get("origen"))
    except Exception:  # noqa: BLE001 — nunca bloquear el alta o el reset
        logger.exception("Error armando CustomMessage trigger=%s", trigger)
    return event
