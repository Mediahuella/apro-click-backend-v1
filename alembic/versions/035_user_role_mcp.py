"""Rol MCP («Conector IA») en users.

Usuarios que solo usan el conector MCP remoto (servicio ``mcp``): no entran al
panel ni reciben correos internos. Se amplía ``ck_users_role``.

Revision ID: 035
Revises: 034
Create Date: 2026-11-16
"""
from alembic import op

revision = "035"
down_revision = "034"
branch_labels = None
depends_on = None

_ROLES_ANTES = "'SUPERADMIN', 'ADMIN', 'SALES', 'KPI_VISUALIZERS'"
_ROLES_AHORA = "'SUPERADMIN', 'ADMIN', 'SALES', 'KPI_VISUALIZERS', 'MCP'"


def upgrade() -> None:
    op.drop_constraint("ck_users_role", "users", type_="check")
    op.create_check_constraint("ck_users_role", "users", f"role IN ({_ROLES_AHORA})")


def downgrade() -> None:
    op.execute("UPDATE users SET status = 'DISABLED' WHERE role = 'MCP'")
    op.drop_constraint("ck_users_role", "users", type_="check")
    # Los usuarios MCP quedan como KPI_VISUALIZERS deshabilitados para no violar el check.
    op.execute("UPDATE users SET role = 'KPI_VISUALIZERS' WHERE role = 'MCP'")
    op.create_check_constraint("ck_users_role", "users", f"role IN ({_ROLES_ANTES})")
