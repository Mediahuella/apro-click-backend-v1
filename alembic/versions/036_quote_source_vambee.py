"""Origen de cotizaciones y pedidos (integración Vambee IA).

- ``quote_requests.source``: ``CARRITO`` | ``APRO_IA`` | ``VAMBEE_IA``. Las
  filas existentes creadas por el webhook ``quotation.created`` de APRO IA
  (tienen ``apro_ia_id`` y no tienen solicitante con email ni carrito) quedan
  en ``APRO_IA``; el resto en ``CARRITO``.
- ``quote_requests.external_id``: id de la cotización en el sistema externo
  que la creó; único por ``source`` (idempotencia del webhook de Vambee).
- ``shopify_orders.source_tag``: origen del pedido (``VAMBEE_IA``) para
  filtrarlo en el panel sin ir a Shopify.

Ver ``docs/VAMBEE_IA_COTIZACIONES.md``.

Revision ID: 036
Revises: 035
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "036"
down_revision = "035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quote_requests",
        sa.Column(
            "source", sa.String(length=32), nullable=False, server_default="CARRITO"
        ),
    )
    op.add_column(
        "quote_requests",
        sa.Column("external_id", sa.String(length=64), nullable=True),
    )
    op.execute(
        """
        UPDATE quote_requests
           SET source = 'APRO_IA'
         WHERE apro_ia_id IS NOT NULL
           AND requested_by_email IS NULL
           AND requested_by_customer_id IS NULL
           AND cart_token IS NULL
        """
    )
    op.create_check_constraint(
        "ck_quote_requests_source",
        "quote_requests",
        "source IN ('CARRITO', 'APRO_IA', 'VAMBEE_IA')",
    )
    op.create_index(
        "uq_quote_requests_source_external_id",
        "quote_requests",
        ["source", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.add_column(
        "shopify_orders",
        sa.Column("source_tag", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("shopify_orders", "source_tag")
    op.drop_index("uq_quote_requests_source_external_id", table_name="quote_requests")
    op.drop_constraint("ck_quote_requests_source", "quote_requests", type_="check")
    op.drop_column("quote_requests", "external_id")
    op.drop_column("quote_requests", "source")
