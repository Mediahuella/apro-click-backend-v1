#!/usr/bin/env python3
"""Pruebas de la API de Vambee IA desde local, contra la API desplegada.

Por defecto corre solo pruebas de LECTURA: no crean ni cambian nada. Con
``--crear`` agrega el ciclo completo de una cotización (crear, repetir, editar,
reenviar sin cambios). Ojo: ``dev`` atiende la tienda PRODUCTIVA, así que
``--crear`` genera una cotización real (Draft Order en Shopify, documento en
APRO IA y correos al vendedor, a los administradores y al cliente de prueba).

Uso (desde backend-v1/):
  python3 scripts/probar_api_vambee.py            # solo lectura
  python3 scripts/probar_api_vambee.py --crear    # además crea y edita una cotización real
  python3 scripts/probar_api_vambee.py -v         # muestra las respuestas completas

Variables (backend-v1/.env o shell):
  VAMBEE_WEBHOOK_API_KEY   — la clave x-api-key
  VAMBEE_TEST_CUSTOMER_ID  — id de Shopify de un contacto de la empresa de pruebas
  VAMBEE_TEST_COMPANY_ID   — opcional, por defecto Seba SPA (única permitida con --crear)
  VAMBEE_TEST_SKUS         — opcional, dos SKU separados por coma
  VAMBEE_TEST_BASE_URL     — opcional, por defecto el dominio de la API

Solo usa la librería estándar. Termina con código 1 si alguna prueba falla.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

RUTA = "/api/v1/quotes/webhooks/vambee"
BASE_POR_DEFECTO = "https://aproclick-api.mediahuella.com"
EMPRESA_PRUEBAS = "3538649272"  # Seba SPA
SKUS_POR_DEFECTO = "04000000200000,00105006000090"
SKU_INEXISTENTE = "NO-EXISTE-PRUEBA"
#: Crear una cotización puede tardar ~20 s (APRO IA + Shopify).
TIMEOUT = 40


def cargar_env() -> None:
    archivo = Path(__file__).resolve().parent.parent / ".env"
    if not archivo.exists():
        return
    for linea in archivo.read_text(encoding="utf-8").splitlines():
        clave, sep, valor = linea.strip().partition("=")
        if sep and clave.startswith("VAMBEE_"):
            os.environ.setdefault(clave, valor.strip().strip("\"'"))


class Pruebas:
    def __init__(self, verboso: bool) -> None:
        self.base = (os.environ.get("VAMBEE_TEST_BASE_URL") or BASE_POR_DEFECTO).rstrip("/")
        self.clave = os.environ.get("VAMBEE_WEBHOOK_API_KEY", "")
        self.cliente = os.environ.get("VAMBEE_TEST_CUSTOMER_ID", "")
        self.empresa = os.environ.get("VAMBEE_TEST_COMPANY_ID") or EMPRESA_PRUEBAS
        self.skus = [
            s.strip() for s in (os.environ.get("VAMBEE_TEST_SKUS") or SKUS_POR_DEFECTO).split(",")
        ]
        self.verboso = verboso
        self.fallas = 0
        self.total = 0

    @property
    def sesion(self) -> dict[str, str]:
        return {"customer_id": self.cliente, "shopify_company_id": self.empresa}

    def post(self, ruta: str, body: Any, clave: str | None = None) -> tuple[int, dict, float]:
        """``(código, respuesta, segundos)``. ``clave=""`` = sin encabezado."""
        clave = self.clave if clave is None else clave
        headers = {"Content-Type": "application/json", "User-Agent": "prueba-api-vambee"}
        if clave:
            headers["x-api-key"] = clave
        datos = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        req = urllib.request.Request(self.base + ruta, data=datos, headers=headers, method="POST")
        inicio = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                codigo, crudo = r.status, r.read()
        except urllib.error.HTTPError as e:
            codigo, crudo = e.code, e.read()
        except OSError as e:
            return 0, {"message": f"Sin respuesta: {e}"}, time.monotonic() - inicio
        try:
            data = json.loads(crudo)
        except ValueError:
            data = {"message": crudo.decode(errors="replace")[:300]}
        return codigo, data if isinstance(data, dict) else {"data": data}, time.monotonic() - inicio

    def informar(
        self, nombre: str, esperado: int, resultado: tuple[int, dict, float],
        revisar: Callable[[dict], str | None] | None = None,
    ) -> dict:
        """Imprime el resultado. ``revisar`` devuelve el problema o ``None``."""
        codigo, resp, segundos = resultado
        problema = None
        if codigo != esperado:
            problema = f"se esperaba {esperado}: {resp.get('message')}"
        elif revisar:
            try:
                problema = revisar(resp.get("data") or {})
            except (KeyError, TypeError, ValueError, IndexError) as e:
                problema = f"respuesta con formato inesperado ({e!r})"
        self.total += 1
        self.fallas += bool(problema)
        print(f"{'FALLA' if problema else 'OK   '} {codigo:>3} {segundos:5.1f}s  {nombre}")
        if problema:
            print(f"            → {problema}")
        if self.verboso:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        return resp.get("data") or {}

    # -- Lectura -----------------------------------------------------------
    def lectura(self) -> None:
        precios = RUTA + "/prices"
        linea = [{"sku": self.skus[0], "quantity": 1}]
        inexistente = f"prueba-inexistente-{int(time.time())}"

        def precios_ok(d: dict) -> str | None:
            recibidos = {p["sku"]: p for p in d["prices"]}
            faltan = [s for s in self.skus if s not in recibidos]
            if faltan:
                return f"sin precio: {', '.join(faltan)}"
            if any(float(p["net_price"]) <= 0 for p in recibidos.values()):
                return "hay un precio en cero"
            if d["tax_included"] is not False:
                return "los precios deberían venir netos"
            if d["not_found"] != [SKU_INEXISTENTE]:
                return f"not_found inesperado: {d['not_found']}"
            return None

        casos: list[tuple[str, int, str, Any, str | None, Callable | None]] = [
            ("Precios: lista del cliente", 200, precios,
             {**self.sesion, "skus": [*self.skus, SKU_INEXISTENTE]}, None, precios_ok),
            ("Precios: sin clave", 401, precios, {**self.sesion, "skus": self.skus}, "", None),
            ("Precios: clave incorrecta", 401, precios, {**self.sesion, "skus": self.skus}, "mala", None),
            ("Precios: cliente inexistente", 403, precios, {"customer_id": "1", "skus": self.skus}, None, None),
            ("Precios: cliente de otra empresa", 403, precios,
             {**self.sesion, "shopify_company_id": "1", "skus": self.skus}, None, None),
            ("Precios: sin customer_id", 400, precios, {"skus": self.skus}, None, None),
            ("Precios: sin SKU", 400, precios, {**self.sesion, "skus": []}, None, None),
            ("Precios: más de 50 SKU", 400, precios,
             {**self.sesion, "skus": [f"X{i}" for i in range(51)]}, None, None),
            ("Cotización: sin clave", 401, RUTA, {}, "", None),
            ("Cotización: JSON mal formado", 400, RUTA, "{esto no es json", None, None),
            ("Cotización: event inválido", 400, RUTA, {**self.sesion, "event": "otro"}, None, None),
            ("Cotización: sin external_id", 400, RUTA,
             {**self.sesion, "event": "quote.created", "lines": linea}, None, None),
            ("Cotización: cliente inexistente", 403, RUTA,
             {"event": "quote.created", "external_id": inexistente, "customer_id": "1", "lines": linea}, None, None),
            ("Cotización: sin productos", 422, RUTA,
             {**self.sesion, "event": "quote.created", "external_id": inexistente, "lines": []}, None, None),
            ("Cotización: ningún SKU existe", 422, RUTA,
             {**self.sesion, "event": "quote.created", "external_id": inexistente,
              "lines": [{"sku": SKU_INEXISTENTE, "quantity": 1}]}, None,
             lambda d: None if d["rejected_lines"] else "falta rejected_lines"),
            ("Cotización: editar una que no existe", 404, RUTA,
             {**self.sesion, "event": "quote.updated", "external_id": inexistente, "lines": linea}, None, None),
        ]
        print("\nPruebas de lectura (no crean nada)")
        with ThreadPoolExecutor(max_workers=4) as pool:
            resultados = pool.map(lambda c: self.post(c[2], c[3], c[4]), casos)
            for (nombre, esperado, _, _, _, revisar), resultado in zip(casos, resultados):
                self.informar(nombre, esperado, resultado, revisar)

    # -- Escritura ---------------------------------------------------------
    def escritura(self) -> None:
        externo = f"prueba-local-{time.strftime('%Y%m%d-%H%M%S')}"
        a, b = self.skus[0], self.skus[1]
        print(f"\nCiclo de una cotización REAL (external_id {externo})")

        def cantidades(d: dict) -> dict[str, int]:
            return {ln["sku"]: ln["quantity"] for ln in d["lines"]}

        def lineas(esperadas: dict[str, int]) -> Callable[[dict], str | None]:
            return lambda d: (
                None if cantidades(d) == esperadas
                else f"productos {cantidades(d)}, se esperaba {esperadas}"
            )

        def creada_ok(d: dict) -> str | None:
            if d["status"] != "COTIZADA":
                return f"quedó {d['status']}: el registro en APRO IA o el Draft Order falló, revisar el log"
            if not (d["folio"] and d["pdf_url"] and d["pay_url"]):
                return "falta folio, pdf_url o pay_url"
            if not d["apro_ia_folio"]:
                return "no se registró en APRO IA (sin apro_ia_folio), revisar el log de quotes"
            if [r["sku"] for r in d["rejected_lines"]] != [SKU_INEXISTENTE]:
                return "rejected_lines no trae el SKU inexistente"
            return lineas({a: 2, b: 1})(d)

        cuerpo = {
            **self.sesion, "event": "quote.created", "external_id": externo,
            "comment": "PRUEBA TÉCNICA de la integración Vambee — no procesar",
            "lines": [{"sku": a, "quantity": 2, "comment": "Prueba"}, {"sku": b, "quantity": 1},
                      {"sku": SKU_INEXISTENTE, "quantity": 1}],
        }
        resultado = self.post(RUTA, cuerpo)
        creada = self.informar("Crear", 201, resultado, creada_ok)
        if resultado[0] != 201:
            print("            Se omite el resto del ciclo: la cotización no se creó.")
            return
        self.informar("Repetir la creación no duplica", 200, self.post(RUTA, cuerpo),
                      lambda d: None if d["id"] == creada.get("id") else "devolvió otra cotización")
        cambio = {**self.sesion, "event": "quote.updated", "external_id": externo,
                  "lines": [{"sku": a, "quantity": 3}, {"sku": b, "quantity": 1}]}
        self.informar("Editar una cantidad", 200, self.post(RUTA, cambio), lineas({a: 3, b: 1}))
        cambio = {**cambio, "lines": [{"sku": a, "quantity": 3}]}
        self.informar("Quitar un producto", 200, self.post(RUTA, cambio), lineas({a: 3}))
        cambio = {**cambio, "lines": [{"sku": a, "quantity": 3}, {"sku": b, "quantity": 2}]}
        self.informar("Agregar un producto", 200, self.post(RUTA, cambio), lineas({a: 3, b: 2}))
        self.informar("Reenviar sin cambios", 200, self.post(RUTA, cambio), lineas({a: 3, b: 2}))
        print(f"\nCotización {creada.get('folio') or creada.get('id')}: anularla desde el panel al terminar.")
        print(f"PDF: {creada.get('pdf_url')}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--crear", action="store_true", help="crea y edita una cotización REAL")
    parser.add_argument("-v", "--verboso", action="store_true", help="muestra las respuestas completas")
    args = parser.parse_args()

    cargar_env()
    p = Pruebas(args.verboso)
    faltan = [n for n, v in (("VAMBEE_WEBHOOK_API_KEY", p.clave), ("VAMBEE_TEST_CUSTOMER_ID", p.cliente)) if not v]
    if faltan:
        print(f"Falta configurar en backend-v1/.env: {', '.join(faltan)}")
        return 2
    if len(p.skus) < 2:
        print("VAMBEE_TEST_SKUS necesita dos SKU separados por coma")
        return 2
    if args.crear and p.empresa != EMPRESA_PRUEBAS:
        print("--crear solo se permite con la empresa de pruebas (Seba SPA)")
        return 2

    print(f"API: {p.base} · empresa {p.empresa}")
    p.lectura()
    if args.crear:
        p.escritura()
    print(f"\n{p.total - p.fallas} de {p.total} pruebas correctas")
    return 1 if p.fallas else 0


if __name__ == "__main__":
    sys.exit(main())
