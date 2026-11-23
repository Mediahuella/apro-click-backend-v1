"""Enlace entre línea de cotización y línea del pedido de Shopify.

``quote_request_lines.order_line_item_gid`` guarda el ``LineItem`` del pedido
que generó la cotización. Con él, editar una cotización ya aceptada propaga
los cambios al pedido (edición de pedidos de Shopify). Las filas existentes
quedan en NULL y se enlazan por variante la primera vez que se editan.

Revision ID: 034
Revises: 033
Create Date: 2026-11-12
"""
from alembic import op
import sqlalchemy as sa

revision = "034"
down_revision = "033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quote_request_lines",
        sa.Column("order_line_item_gid", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("quote_request_lines", "order_line_item_gid")
