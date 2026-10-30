"""seed the organizations the frontend routes to

Revision ID: a7c1e2d3f4b5
Revises: f3a1b2c4d5e6
Create Date: 2026-10-30 12:55:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a7c1e2d3f4b5'
down_revision: Union[str, None] = 'f3a1b2c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # b3e1f0a72c44 seeded org 1 with slug 'default', but the frontend
    # (src/orgs.ts) and the chat router (DEFAULT_ORG_SLUG) both resolve
    # 'sitare' -- so on every fresh database every question 404'd with
    # "Unknown organization 'sitare'" until someone fixed the row by hand.
    # Rename it where it is still the untouched seed; a deploy that already
    # renamed org 1 themselves is left exactly as is.
    op.execute(
        """
        UPDATE organizations
        SET name = 'Sitare University', slug = 'sitare', updated_at = now()
        WHERE id = 1 AND slug = 'default'
        """
    )
    # The second tenant the frontend knows about. Id left to the sequence
    # (fast-forwarded by the earlier seed), so this never collides.
    op.execute(
        """
        INSERT INTO organizations (name, slug, created_at, updated_at)
        SELECT 'Goqii Technologies', 'goqii', now(), now()
        WHERE NOT EXISTS (SELECT 1 FROM organizations WHERE slug = 'goqii')
        """
    )


def downgrade() -> None:
    op.execute("UPDATE organizations SET slug = 'default', name = 'Default Organization' WHERE id = 1 AND slug = 'sitare'")
    op.execute("DELETE FROM organizations WHERE slug = 'goqii' AND NOT EXISTS (SELECT 1 FROM users WHERE users.org_id = organizations.id)")
