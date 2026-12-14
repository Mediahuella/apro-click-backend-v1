"""Origen de la cotización (quote_requests.source).

Distingue las cotizaciones que el cliente pidió en el sitio web (bloque del
carrito, ``CARRITO``) de las que llegaron directo desde APRO IA (webhook
``quotation.created``, ``APRO_IA``). ``VAMBEE_IA`` queda reservado para el
webhook del chat de Vambee, cuya migración (``039``) agrega solo
``external_id`` y ``shopify_orders.source_tag``.

Las filas existentes creadas desde APRO IA se reconocen porque no tienen
solicitante (email ni customer de Shopify) ni carrito, y sí folio o id de
APRO IA; el resto queda en ``CARRITO``.

Revision ID: 038
Revises: 037
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op

revision = "038"
down_revision = "037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quote_requests",
        sa.Column(
            "source", sa.String(length=32), nullable=False, server_default="CARRITO"
        ),
    )
    op.execute(
        """
        UPDATE quote_requests
           SET source = 'APRO_IA'
         WHERE requested_by_email IS NULL
           AND requested_by_customer_id IS NULL
           AND cart_token IS NULL
           AND (apro_ia_id IS NOT NULL OR apro_ia_folio IS NOT NULL)
        """
    )
    op.create_check_constraint(
        "ck_quote_requests_source",
        "quote_requests",
        "source IN ('CARRITO', 'APRO_IA', 'VAMBEE_IA')",
    )
    op.create_index("ix_quote_requests_source", "quote_requests", ["source"])


def downgrade() -> None:
    op.drop_index("ix_quote_requests_source", table_name="quote_requests")
    op.drop_constraint("ck_quote_requests_source", "quote_requests", type_="check")
    op.drop_column("quote_requests", "source")
