"""Mensajes del panel cuando Shopify rechaza la aprobación de una solicitud."""
from __future__ import annotations

import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parent.parent
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))
SHARED_ROOT = SERVICE_ROOT / "shared"
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(1, str(SHARED_ROOT))

from utils.mensajes_error_shopify import mensaje_error_aprobacion  # noqa: E402
from utils.shopify_customers import ShopifyAPIError  # noqa: E402

DATOS = {
    "company_name": "COMERCIALIZADORA NUÑEZ LIMITADA",
    "contact_email": "ventas@ejemplo.cl",
    "contact_phone": "+56 914044497",
}


def _error(code: str, message: str, field: list[str]) -> ShopifyAPIError:
    return ShopifyAPIError(
        422,
        {
            "userErrors": [{"code": code, "message": message, "field": field}],
            "message": "companyCreate (cliente nuevo)",
        },
    )


def test_telefono_invalido_explica_el_dato_y_que_hacer():
    msg = mensaje_error_aprobacion(
        _error("INVALID", "Phone is invalid", ["input", "companyContact", "phone"]),
        **DATOS,
    )
    assert "teléfono del contacto (+56 914044497)" in msg
    assert "no lo reconoce como un número válido" in msg
    assert "userErrors" not in msg and "code=" not in msg


def test_telefono_tomado():
    msg = mensaje_error_aprobacion(
        _error("TAKEN", "Phone has already been taken", ["input", "companyContact", "phone"]),
        **DATOS,
    )
    assert "ya lo tiene otro cliente" in msg


def test_telefono_de_la_sucursal():
    msg = mensaje_error_aprobacion(
        _error("INVALID", "Phone is invalid", ["input", "companyLocation", "phone"]),
        **DATOS,
    )
    assert "teléfono de la sucursal" in msg


def test_email_tomado():
    msg = mensaje_error_aprobacion(
        _error("TAKEN", "Email has already been taken", ["input", "companyContact", "email"]),
        **DATOS,
    )
    assert "ventas@ejemplo.cl" in msg and "ya lo usa otro cliente" in msg


def test_direccion():
    msg = mensaje_error_aprobacion(
        _error("INVALID", "Zip is invalid", ["input", "companyLocation", "shippingAddress", "zip"]),
        **DATOS,
    )
    assert "código postal" in msg


def test_contacto_de_otra_empresa():
    exc = ShopifyAPIError(
        422,
        {"userErrors": [{"message": "Customer is already associated with a company contact: X", "code": "INVALID_INPUT", "field": ["companyId"]}]},
    )
    msg = mensaje_error_aprobacion(exc, **DATOS)
    assert "ya es contacto de otra empresa" in msg


def test_sin_acceso_a_shopify():
    msg = mensaje_error_aprobacion(ShopifyAPIError(401, {"raw": "Unauthorized"}), **DATOS)
    assert "perdió el acceso a Shopify" in msg


def test_error_desconocido_no_muestra_detalle_tecnico():
    msg = mensaje_error_aprobacion(
        _error("INTERNAL", "Something odd", ["input", "foo"]),
        **DATOS,
    )
    assert "COMERCIALIZADORA NUÑEZ LIMITADA" in msg
    assert "Something odd" not in msg
