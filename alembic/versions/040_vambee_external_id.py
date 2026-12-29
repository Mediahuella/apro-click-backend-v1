"""Cotizaciones y pedidos de Vambee IA.

- ``quote_requests.external_id``: id de la cotización en el sistema externo
  que la creó; único por ``source`` (idempotencia del webhook de Vambee).
- ``shopify_orders.source_tag``: origen del pedido (``VAMBEE_IA``) para
  filtrarlo en el panel sin ir a Shopify.

``quote_requests.source`` ya existe desde la ``038``.
Ver ``docs/VAMBEE_IA_COTIZACIONES.md``.

Revision ID: 040
Revises: 039
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "040"
down_revision = "039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quote_requests",
        sa.Column("external_id", sa.String(length=64), nullable=True),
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
    op.drop_column("quote_requests", "external_id")
