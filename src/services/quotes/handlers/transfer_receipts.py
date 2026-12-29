"""Envío en segundo plano de los comprobantes de transferencia a APRO IA.

La invoca ``transfer_receipt_service.enqueue_send`` de forma asíncrona con
``{"receipt_id": "<uuid>"}``. APRO IA puede tardar más de 30 s en responder, por
eso no se envía dentro de la petición del cliente.
"""
from __future__ import annotations

import sys
from pathlib import Path

from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

# ============================================================================
# CONFIGURAR PATHS PRIMERO (raíz del servicio = carpeta del servicio)
# ============================================================================
service_root = Path(__file__).resolve().parent.parent
for path in (service_root, service_root / "shared"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import database.models  # noqa: E402,F401 — registra todas las relaciones del ORM
from services import transfer_receipt_service  # noqa: E402

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def lambda_handler(event: dict, context: LambdaContext) -> dict:
    receipt_id = str(event["receipt_id"])
    enviado = transfer_receipt_service.send_to_apro_ia(receipt_id)
    logger.info(
        "Envío de comprobante terminado",
        extra={"receipt_id": receipt_id, "enviado": enviado},
    )
    return {"enviado": enviado}
