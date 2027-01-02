"""Vendor portal: contacts, questionnaire review, registry checks (Phase 5, ADR 0052)

- engagement_contacts: a vendor contact (a Keycloak user with the
  vendor_contact role) and the one engagement they may answer for.
  Tenant-owned, under row-level security. At most one active row per
  Keycloak user (a partial unique index), so a contact is limited to one
  vendor relationship. The portal finds a signed-in contact's engagement,
  across orgs, through vendoriq_engagement_for_contact(sub), a narrow
  SECURITY DEFINER function like the invite lookup (migration 0005);
- questionnaire_answers: status "answered" (the vendor's own answer), and
  who reviewed it and when (the client's accept or edit);
- vendor_documents.registry_check: an analyst's confirmation of an ISO
  certificate on its certification body's public register, which lifts
  the document to VERIFIED_REGISTRY.

Revision ID: 0014
Revises: 0013
Create Date: 2027-01-02

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "vendoriq_app"
SYSTEM_ROLE = "vendoriq_system"
TENANT_TABLES = ("engagement_contacts",)  # tests/test_rls.py reads this
ORG = "NULLIF(current_setting('app.org_id', true), '')::uuid"
FUNCTIONS = ("vendoriq_engagement_for_contact(text)",)

JSON_DOCUMENT = sa.JSON().with_variant(JSONB(), "postgresql")
OLD_STATUSES = "status IN ('suggested', 'accepted', 'edited', 'unanswered')"
NEW_STATUSES = "status IN ('suggested', 'answered', 'accepted', 'edited', 'unanswered')"

CONTACT_FUNCTION = """
CREATE FUNCTION vendoriq_engagement_for_contact(user_id text)
RETURNS SETOF engagement_contacts
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
    SELECT * FROM public.engagement_contacts
    WHERE keycloak_user_id = user_id AND status = 'active'
$$
"""


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "engagement_contacts",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("org_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("engagement_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("keycloak_user_id", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("invited_by", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')", name="ck_engagement_contacts_status"
        ),
        sa.ForeignKeyConstraint(
            ["engagement_id"], ["vendor_engagements.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_engagement_contacts_org_id_created_at",
        "engagement_contacts",
        ["org_id", "created_at"],
    )
    op.create_index(
        "ix_engagement_contacts_engagement_id", "engagement_contacts", ["engagement_id"]
    )
    op.create_index(
        "uq_engagement_contacts_active_user",
        "engagement_contacts",
        ["keycloak_user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
        sqlite_where=sa.text("status = 'active'"),
    )

    with op.batch_alter_table("questionnaire_answers") as batch:
        batch.drop_constraint("ck_questionnaire_answers_status", type_="check")
        batch.create_check_constraint("ck_questionnaire_answers_status", NEW_STATUSES)
        batch.add_column(sa.Column("reviewed_by", sa.String(length=255), nullable=True))
        batch.add_column(
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)
        )
    op.add_column(
        "vendor_documents", sa.Column("registry_check", JSON_DOCUMENT, nullable=True)
    )

    if not _postgres():
        return
    # Tenant-owned: the app reads, adds and revokes (an update); never deletes
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON engagement_contacts TO {APP_ROLE}")
    op.execute("ALTER TABLE engagement_contacts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE engagement_contacts FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON engagement_contacts TO {APP_ROLE} "
        f"USING (org_id = {ORG}) WITH CHECK (org_id = {ORG})"
    )
    # The contact lookup, across orgs: the function's owner reads every row
    op.execute(f"GRANT SELECT ON engagement_contacts TO {SYSTEM_ROLE}")
    op.execute(
        f"CREATE POLICY system_contact_lookup ON engagement_contacts "
        f"FOR SELECT TO {SYSTEM_ROLE} USING (true)"
    )
    op.execute(CONTACT_FUNCTION)
    for fn in FUNCTIONS:
        op.execute(f"ALTER FUNCTION {fn} OWNER TO {SYSTEM_ROLE}")
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")


def downgrade() -> None:
    if _postgres():
        for fn in FUNCTIONS:
            op.execute(f"DROP FUNCTION IF EXISTS {fn}")
    op.drop_column("vendor_documents", "registry_check")
    # Rows only the new status allows would break the old constraint
    op.execute(
        "UPDATE questionnaire_answers SET status = 'suggested' WHERE status = 'answered'"
    )
    with op.batch_alter_table("questionnaire_answers") as batch:
        batch.drop_column("reviewed_at")
        batch.drop_column("reviewed_by")
        batch.drop_constraint("ck_questionnaire_answers_status", type_="check")
        batch.create_check_constraint("ck_questionnaire_answers_status", OLD_STATUSES)
    op.drop_index(
        "uq_engagement_contacts_active_user", table_name="engagement_contacts"
    )
    op.drop_index(
        "ix_engagement_contacts_engagement_id", table_name="engagement_contacts"
    )
    op.drop_index(
        "ix_engagement_contacts_org_id_created_at", table_name="engagement_contacts"
    )
    op.drop_table("engagement_contacts")
