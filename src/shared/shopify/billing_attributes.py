"""Datos de facturación de un pedido B2B como atributos del pedido de Shopify.

Son los mismos atributos que escribe la extensión de checkout ``manejo-factura``
(``Documento``, ``Rut``, ``Razon Social``, ``Giro``, ``Region``, ``Dirección``,
``Vendedor``), resueltos desde ``companies`` y el vendedor SALES de la empresa.

Compartido entre servicios:
  - ``shopify``: endpoint ``POST /api/checkout/billing-metadata`` que llama la
    extensión durante el checkout.
  - ``quotes``: un pedido creado desde una cotización con ``draftOrderComplete``
    no pasa por el checkout, así que el backend pone los atributos en el Draft
    Order antes de completarlo (si no, el pedido queda sin datos de facturación,
    como pasó con #1161 y #1162).
"""
from __future__ import annotations

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from database.models.company import Company
from database.models.user import User
from database.models.user_company import UserCompany

#: La extensión de checkout fija siempre este valor, sin importar lo que diga el CRM.
DOCUMENTO_CHECKOUT = "Factura"


def _texto(valor: str | None) -> str:
    return (valor or "").strip()


def vendedor_sap(session: Session, company: Company) -> str:
    """``codigo_sap`` del vendedor SALES activo de la empresa (vacío si no hay)."""
    asignado = exists().where(
        UserCompany.user_id == User.id,
        UserCompany.company_id == company.id,
    )
    seller = session.execute(
        select(User)
        .where(User.role == "SALES")
        .where(User.status == "ACTIVE")
        .where(User.codigo_sap.is_not(None))
        .where(User.codigo_sap != "")
        .where(or_(User.company_id == company.id, asignado))
        .order_by(User.codigo_sap.asc())
        .limit(1)
    ).scalar_one_or_none()
    return _texto(seller.codigo_sap) if seller else ""


def atributos_facturacion(session: Session, company: Company) -> dict[str, str]:
    """Atributos de facturación del CRM, con los nombres que espera el pedido.

    ``Documento`` es el ``billing_documento`` del CRM; quien pone los atributos
    en un pedido debe fijarlo en ``DOCUMENTO_CHECKOUT`` igual que la extensión.
    """
    attrs: dict[str, str] = {}
    if _texto(company.billing_documento):
        attrs["Documento"] = _texto(company.billing_documento)
    if _texto(company.billing_rut):
        attrs["Rut"] = _texto(company.billing_rut)
    razon = _texto(company.billing_razon_social) or _texto(company.name)
    if razon:
        attrs["Razon Social"] = razon
    if _texto(company.billing_giro):
        attrs["Giro"] = _texto(company.billing_giro)
    if _texto(company.billing_region):
        attrs["Region"] = _texto(company.billing_region)
    if _texto(company.billing_direccion):
        attrs["Dirección"] = _texto(company.billing_direccion)
    vendedor = vendedor_sap(session, company)
    if vendedor:
        attrs["Vendedor"] = vendedor
    return attrs


def atributos_pedido(session: Session, shopify_company_id: str) -> list[dict[str, str]]:
    """``customAttributes`` para un Draft Order/pedido de la empresa, igual que el checkout.

    Acepta el id numérico o el GID de la Company. Lista vacía si la empresa no
    está en el CRM.
    """
    nid = _texto(shopify_company_id).rsplit("/", 1)[-1]
    if not nid:
        return []
    company = session.execute(
        select(Company).where(Company.shopify_company_id == nid)
    ).scalar_one_or_none()
    if company is None:
        return []
    attrs = atributos_facturacion(session, company)
    attrs["Documento"] = DOCUMENTO_CHECKOUT
    return [{"key": k, "value": v} for k, v in attrs.items()]
