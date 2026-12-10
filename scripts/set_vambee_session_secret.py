#!/usr/bin/env python3
"""Carga el secreto de la sesión firmada de Vambee IA en Shopify.

El app embed ``apro-click.vambee-session`` (theme app extension del conector)
firma la sesión del cliente logueado con ``hmac_sha256`` usando el valor del
metafield **app-data** ``vambee.session_secret`` de la instalación de la app
(``AppInstallation``). Ese metafield no se ve en el admin de Shopify y solo lo
lee el Liquid de nuestra app (``app.metafields``); el navegador recibe solo la
firma. El backend (servicio ``quotes``) verifica con el mismo valor en
``VAMBEE_SESSION_SECRET``.

Toma el secreto de ``VAMBEE_SESSION_SECRET`` (``backend-v1/.env``). Después de
correrlo, redeployar ``quotes`` con la misma variable: desde ese momento la
firma es obligatoria en el webhook.

Uso:
  python3 scripts/set_vambee_session_secret.py            # dry-run: muestra qué haría
  python3 scripts/set_vambee_session_secret.py --apply    # escribe el metafield
  python3 scripts/set_vambee_session_secret.py --apply --clear  # lo borra (apaga la firma en la tienda)

Variables de entorno (desde .env raíz o shell):
  DATABASE_URL           — PostgreSQL (token offline de la tienda)
  VAMBEE_SESSION_SECRET  — el secreto (openssl rand -hex 32)
  SHOPIFY_SHOP           — opcional, fuerza la tienda
  SHOPIFY_API_VERSION    — opcional, default 2026-04
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS))

from backfill_company_credit_metafield import _graphql, _resolve_store  # noqa: E402

import os  # noqa: E402

NAMESPACE = "vambee"
KEY = "session_secret"

_INSTALLATION = "query { currentAppInstallation { id } }"

_SET = """
mutation SetVambeeSecret($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) {
    metafields { id namespace key }
    userErrors { field message }
  }
}
"""

_DELETE = """
mutation BorrarVambeeSecret($metafields: [MetafieldIdentifierInput!]!) {
  metafieldsDelete(metafields: $metafields) {
    deletedMetafields { key namespace ownerId }
    userErrors { field message }
  }
}
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="escribe en Shopify")
    parser.add_argument("--clear", action="store_true", help="borra el metafield")
    args = parser.parse_args()

    secret = (os.environ.get("VAMBEE_SESSION_SECRET") or "").strip()
    if not args.clear and len(secret) < 32:
        print("VAMBEE_SESSION_SECRET vacío o muy corto (mínimo 32 caracteres; usar openssl rand -hex 32)")
        return 1

    shop_domain, token = _resolve_store()
    owner = _graphql(shop_domain, token, _INSTALLATION, {})["currentAppInstallation"]["id"]
    accion = "Borrar" if args.clear else "Escribir"
    print(f"Tienda: {shop_domain}\nInstalación: {owner}\n{accion} metafield {NAMESPACE}.{KEY}")
    if not args.apply:
        print("Dry-run: no se escribió nada (usar --apply)")
        return 0

    if args.clear:
        data = _graphql(shop_domain, token, _DELETE, {
            "metafields": [{"ownerId": owner, "namespace": NAMESPACE, "key": KEY}],
        })
        errs = data["metafieldsDelete"]["userErrors"]
    else:
        data = _graphql(shop_domain, token, _SET, {
            "metafields": [{
                "ownerId": owner,
                "namespace": NAMESPACE,
                "key": KEY,
                "type": "single_line_text_field",
                "value": secret,
            }],
        })
        errs = data["metafieldsSet"]["userErrors"]
    if errs:
        print(f"Error: {errs}")
        return 1
    print("Listo")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
