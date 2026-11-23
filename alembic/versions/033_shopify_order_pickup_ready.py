"""Marca de «listo para retiro» y dirección de despacho en shopify_orders.

El panel marca un pedido de retiro como listo (``fulfillmentOrderLineItemsPreparedForPickup``,
Shopify avisa al cliente) y después como retirado (fulfillment). El payload REST
del webhook no informa el primer paso, así que se guarda aquí.

``shipping_address`` guarda la dirección de despacho del payload del webhook
para mostrarla en el detalle del panel. Las filas existentes quedan en NULL y
el detalle la completa desde Shopify la primera vez que se abre.

Revision ID: 033
Revises: 032
Create Date: 2026-11-11
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "033"
down_revision = "032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "shopify_orders",
        sa.Column("shipping_address", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "shopify_orders",
        sa.Column("pickup_ready_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("shopify_orders", "shipping_address")
    op.drop_column("shopify_orders", "pickup_ready_at")
