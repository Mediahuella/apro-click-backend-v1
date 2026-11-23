"""Resolución de `note_attributes` desde `companies` + vendedor (`users.codigo_sap`)."""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import select

from database.engine import get_session
from database.models.company import Company
from database.models.shopify import ShopifyAppInstallation
from shopify.billing_attributes import atributos_facturacion

logger = logging.getLogger(__name__)


def normalize_shop_domain(shop: str) -> str:
    s = (shop or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        from urllib.parse import urlparse

        s = urlparse(s).hostname or ""
        s = s.strip().lower()
    s = s.removesuffix(".")
    if not s.endswith(".myshopify.com"):
        if "." not in s:
            s = f"{s}.myshopify.com"
    return s


_gid_company = re.compile(
    r"^gid://shopify/Company/(\d+)\s*$", re.IGNORECASE
)


def normalize_shopify_company_id(raw: str) -> str:
    """
    Acepta id numérico o GID `gid://shopify/Company/...`.
    Devuelve el id normalmente numérico como string.
    """
    s = (raw or "").strip()
    if not s:
        return ""
    m = _gid_company.match(s)
    if m:
        return m.group(1)
    return s


def resolve_billing_for_checkout(
    shop_domain: str,
    shopify_company_id: str,
    checkout_token: str | None,
    campaign: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Resuelve datos de facturación CRM y el mapa para note attributes de Shopify.

    Returns:
        ``note_attributes``: claves con los nombres esperados en la orden Shopify.
        ``billing``: mismos datos con claves estables (snake_case) para la UI / logs.
    """
    _ = (checkout_token, campaign)
    empty: tuple[dict[str, str], dict[str, str]] = ({}, {})
    nid = normalize_shopify_company_id(shopify_company_id)
    if not nid:
        return empty

    with get_session() as session:
        company = session.execute(
            select(Company).where(Company.shopify_company_id == nid)
        ).scalar_one_or_none()

        if company is None:
            logger.info(
                "checkout billing: no company for shopify_company_id=%s", nid
            )
            return empty

        inst = session.execute(
            select(ShopifyAppInstallation).where(
                ShopifyAppInstallation.shop_domain == shop_domain
            )
        ).scalar_one_or_none()
        if inst and inst.company_id and inst.company_id != company.id:
            logger.warning(
                "checkout billing: shopify_company_id resolvió company %s pero "
                "shopify_app_installations.company_id es %s para shop %s",
                company.id,
                inst.company_id,
                shop_domain,
            )
            return empty

        # Misma lógica que usa quotes al completar un Draft Order (shared/shopify).
        note_attributes = atributos_facturacion(session, company)

    claves = {
        "Documento": "documento",
        "Rut": "rut",
        "Razon Social": "razon_social",
        "Giro": "giro",
        "Region": "region",
        "Dirección": "direccion",
        "Vendedor": "vendedor",
    }
    billing: dict[str, str] = {claves[k]: v for k, v in note_attributes.items() if k in claves}

    return note_attributes, billing


def resolve_note_attributes(
    shop_domain: str,
    shopify_company_id: str,
    checkout_token: str | None,
    campaign: dict[str, Any],
) -> dict[str, str]:
    """Sólo el mapa para ``applyAttributeChange`` (retrocompatibilidad interna)."""
    attrs, _ = resolve_billing_for_checkout(
        shop_domain, shopify_company_id, checkout_token, campaign
    )
    return attrs
