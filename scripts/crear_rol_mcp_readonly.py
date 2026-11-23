#!/usr/bin/env python3
"""Crea (o actualiza) el rol de PostgreSQL de solo lectura del conector MCP.

El conector MCP remoto (servicio ``mcp``) permite SQL libre a administradores: la
barrera real contra escrituras es este rol, que solo tiene ``SELECT``.

- Rol ``aproclick_mcp_ro``: LOGIN, ``SELECT`` sobre todas las tablas de ``public`` y
  sobre las que se creen después (default privileges del usuario que corre las
  migraciones, o sea el de ``DATABASE_URL``).
- **Sin** acceso a ``shopify_app_installations`` (guarda el token offline de Shopify).
- ``default_transaction_read_only = on``, ``statement_timeout = 15s`` y límite de
  10 conexiones a nivel de rol.
- Única escritura permitida: la función ``mcp_activar_usuario(uuid)`` (SECURITY
  DEFINER, dueña ``DATABASE_URL``), que solo pasa de ``PENDING`` a ``ACTIVE`` a un
  usuario SUPERADMIN/ADMIN/MCP tras su primer login en el conector. El conector la
  llama en una transacción propia; las herramientas de consulta corren en
  transacciones de solo lectura, donde la función falla.

Con ``--apply`` genera una clave nueva y escribe ``MCP_DATABASE_URL`` en
``backend-v1/.env`` (no la imprime). Correrlo de nuevo rota la clave: hay que
redeployar ``mcp`` después.

Uso (desde backend-v1/):
  python3 scripts/crear_rol_mcp_readonly.py            # dry-run: muestra el SQL
  python3 scripts/crear_rol_mcp_readonly.py --apply
  python3 scripts/crear_rol_mcp_readonly.py --apply --sin-rotar   # sin cambiar la clave
"""
from __future__ import annotations

import argparse
import re
import secrets
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

_SCRIPTS = Path(__file__).resolve().parent
_ROOT = _SCRIPTS.parent
sys.path.insert(0, str(_SCRIPTS))
from dotenv_loader import load_root_dotenv_defaults  # noqa: E402

load_root_dotenv_defaults(_ROOT)

import os  # noqa: E402

import psycopg2  # noqa: E402
from psycopg2 import sql  # noqa: E402

ROL = "aproclick_mcp_ro"
TABLAS_EXCLUIDAS = ("shopify_app_installations",)


FUNCION_ACTIVAR = """
CREATE OR REPLACE FUNCTION public.mcp_activar_usuario(p_user_id uuid)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    UPDATE users SET status = 'ACTIVE', updated_at = now()
     WHERE id = p_user_id AND status = 'PENDING'
       AND role IN ('SUPERADMIN', 'ADMIN', 'MCP')
    RETURNING true
$fn$
"""


def sentencias(clave: str | None, base: str, duenio: str) -> list[sql.Composable]:
    rol = sql.Identifier(ROL)
    out: list[sql.Composable] = [
        sql.SQL(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {nombre}) "
            "THEN CREATE ROLE {rol} LOGIN; END IF; END $$"
        ).format(nombre=sql.Literal(ROL), rol=rol),
    ]
    if clave:
        out.append(sql.SQL("ALTER ROLE {rol} WITH LOGIN NOINHERIT "
                           "CONNECTION LIMIT 10 PASSWORD {clave}").format(rol=rol, clave=sql.Literal(clave)))
    out += [
        sql.SQL("ALTER ROLE {rol} SET default_transaction_read_only = on").format(rol=rol),
        sql.SQL("ALTER ROLE {rol} SET statement_timeout = '15s'").format(rol=rol),
        sql.SQL("GRANT CONNECT ON DATABASE {db} TO {rol}").format(db=sql.Identifier(base), rol=rol),
        sql.SQL("GRANT USAGE ON SCHEMA public TO {rol}").format(rol=rol),
        sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {rol}").format(rol=rol),
        sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {duenio} IN SCHEMA public GRANT SELECT ON TABLES TO {rol}")
        .format(duenio=sql.Identifier(duenio), rol=rol),
    ]
    for tabla in TABLAS_EXCLUIDAS:
        out.append(sql.SQL("REVOKE ALL ON TABLE public.{t} FROM {rol}").format(t=sql.Identifier(tabla), rol=rol))
    out += [
        sql.SQL(FUNCION_ACTIVAR),
        sql.SQL("REVOKE ALL ON FUNCTION public.mcp_activar_usuario(uuid) FROM PUBLIC"),
        sql.SQL("GRANT EXECUTE ON FUNCTION public.mcp_activar_usuario(uuid) TO {rol}").format(rol=rol),
    ]
    return out


def url_del_rol(database_url: str, clave: str) -> str:
    partes = urlsplit(database_url)
    host = partes.hostname or ""
    puerto = f":{partes.port}" if partes.port else ""
    netloc = f"{ROL}:{quote(clave, safe='')}@{host}{puerto}"
    return urlunsplit((partes.scheme, netloc, partes.path, partes.query, partes.fragment))


def escribir_env(clave_env: str, valor: str) -> None:
    ruta = _ROOT / ".env"
    texto = ruta.read_text(encoding="utf-8") if ruta.exists() else ""
    linea = f"{clave_env}={valor}"
    if re.search(rf"^{clave_env}=.*$", texto, flags=re.M):
        texto = re.sub(rf"^{clave_env}=.*$", lambda _: linea, texto, flags=re.M)
    else:
        texto = texto.rstrip("\n") + f"\n\n# Conector MCP: rol de solo lectura (scripts/crear_rol_mcp_readonly.py)\n{linea}\n"
    ruta.write_text(texto, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Ejecuta los cambios (por defecto solo muestra el SQL)")
    parser.add_argument("--sin-rotar", action="store_true",
                        help="No cambia la clave del rol (usa MCP_DATABASE_URL actual para verificar)")
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        print("error: falta DATABASE_URL", file=sys.stderr)
        return 1

    clave = None if args.sin_rotar else secrets.token_urlsafe(32)
    conn = psycopg2.connect(database_url, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            base, duenio = cur.fetchone()
            stmts = sentencias(clave, base, duenio)
            print(f"BD {base}, dueño de las tablas {duenio}, rol {ROL}")
            for s in stmts:
                texto = s.as_string(cur)
                print("  " + (texto.replace(clave, "<clave nueva>") if clave else texto).strip() + ";")
            if not args.apply:
                print("\nDry-run: no se cambió nada. Usa --apply para ejecutar.")
                return 0
            for s in stmts:
                cur.execute(s)
        conn.commit()
    finally:
        conn.close()

    if clave:
        escribir_env("MCP_DATABASE_URL", url_del_rol(database_url, clave))
        url_rol = url_del_rol(database_url, clave)
    else:
        url_rol = os.environ.get("MCP_DATABASE_URL", "")
    # Verificación: el rol nuevo lee pero no escribe.
    prueba = psycopg2.connect(url_rol, connect_timeout=10)
    try:
        with prueba.cursor() as cur:
            cur.execute("SELECT count(*) FROM companies")
            print(f"OK lectura: {cur.fetchone()[0]} empresas")
            for intento in ("SET TRANSACTION READ WRITE", "UPDATE companies SET name = name WHERE false"):
                try:
                    cur.execute(intento)
                    print(f"ALERTA: se permitió «{intento}»")
                except psycopg2.Error as exc:
                    print(f"OK bloqueado: {intento} → {exc.pgcode} {str(exc).splitlines()[0]}")
                prueba.rollback()
            try:
                cur.execute("SELECT 1 FROM shopify_app_installations LIMIT 1")
                print("ALERTA: el rol puede leer shopify_app_installations")
            except psycopg2.Error:
                print("OK sin acceso a shopify_app_installations")
    finally:
        prueba.close()
    if clave:
        print("\nMCP_DATABASE_URL quedó en backend-v1/.env. Redeploya el servicio mcp.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
