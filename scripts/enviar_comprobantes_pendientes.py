#!/usr/bin/env python3
"""Envía a APRO IA los comprobantes de transferencia que quedaron pendientes.

Sirve para los que se subieron con el envío apagado o en QA y para reintentar
los que fallaron. Solo toma el comprobante vigente de cada pedido que siga sin
resolver; con ``APRO_IA_RECEIPTS_ENV=qa``, solo los de empresas de prueba.

Uso:
  python3 scripts/enviar_comprobantes_pendientes.py            # dry-run
  python3 scripts/enviar_comprobantes_pendientes.py --apply    # envía

Variables de entorno (desde .env raíz o shell):
  DATABASE_URL, APRO_IA_RECEIPTS_ENV, APRO_IA_RECEIPTS_URL o _QA,
  APRO_IA_BEARER_TOKEN o _QA,
  APRO_IA_QA_ALLOWED_RUTS, QUOTES_PUBLIC_BASE_URL y QUOTES_PDF_LINK_SECRET.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
_ROOT = _SCRIPTS.parent

sys.path.insert(0, str(_SCRIPTS))
from dotenv_loader import load_root_dotenv_defaults  # noqa: E402

load_root_dotenv_defaults(_ROOT)
# quote_service crea clientes de AWS al importarse.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

for p in (_ROOT / "src" / "shared", _ROOT / "src" / "services" / "quotes"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import database.models  # noqa: E402,F401
from database.engine import get_session  # noqa: E402
from services import apro_ia_client, transfer_receipt_service  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="Envía (por defecto, dry-run).")
    args = parser.parse_args()

    with get_session() as session:
        ids = transfer_receipt_service.pending_receipt_ids(session)
    print(f"Comprobantes pendientes de envío ({apro_ia_client.comprobantes_env()}): {len(ids)}")
    if not args.apply:
        for receipt_id in ids:
            print(f"  {receipt_id}")
        print("Dry-run: no se envió nada. Usa --apply para enviar.")
        return 0
    if not apro_ia_client.comprobantes_habilitados():
        print("error: falta la URL de comprobantes del ambiente elegido", file=sys.stderr)
        return 1
    fallidos = 0
    for receipt_id in ids:
        enviado = transfer_receipt_service.send_to_apro_ia(receipt_id)
        fallidos += not enviado
        print(f"  {receipt_id}  {'enviado' if enviado else 'ERROR (ver apro_ia_error)'}")
    return 1 if fallidos else 0


if __name__ == "__main__":
    raise SystemExit(main())
