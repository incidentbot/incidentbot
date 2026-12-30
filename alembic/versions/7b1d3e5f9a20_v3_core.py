"""v3: permissions, proposals, reports, reliable delivery and a fuller record

Adds columns and tables and removes nothing, so v2 data carries over and
`alembic downgrade eeebefcd37d6` restores the v2 schema. The downgrade drops
what only v3 knows: owners, tokens, reports, proposals and service profiles.

Revision ID: 7b1d3e5f9a20
Revises: eeebefcd37d6
Create Date: 2026-12-28 16:40:09.383566

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '7b1d3e5f9a20'
down_revision = 'eeebefcd37d6'
branch_labels = None
depends_on = None


# An earlier migration dropped these keys by accident.
CHILD_TABLES = (
    'gitlabissuerecord',
    'incidentparticipant',
    'jiraissuerecord',
    'pagerdutyincidentrecord',
    'phareincidentrecord',
    'postmortemrecord',
    'statuspageincidentrecord',
)


def _restore_parent_keys():
    # NOT VALID skips rows whose incident is already gone. They stay as they are,
    # and new rows are checked.
    for table in CHILD_TABLES:
        op.execute(
            f'ALTER TABLE {table} ADD CONSTRAINT {table}_parent_fkey '
            'FOREIGN KEY (parent) REFERENCES incidentrecord (id) '
            'ON DELETE CASCADE NOT VALID'
        )


def _backfill():
    # v2 made channels private only for private and security incidents.
    op.execute(
        'UPDATE incidentrecord SET restricted = true '
        'WHERE has_private_channel OR is_security_incident'
    )

    # The timeline says when an incident reached its final status. Where it does
    # not, resolved_at stays empty: updated_at would be a guess, because any later
    # change moved it.
    from incidentbot.configuration.settings import settings

    final = [name for name, status in settings.statuses.items() if status.final]
    op.get_bind().execute(
        sa.text(
            """
            UPDATE incidentrecord AS i SET resolved_at = (
                SELECT max(e.created_at) FROM incidentevent AS e
                WHERE e.parent = i.id
                AND lower(e.text) = 'the incident status was changed to ' || lower(i.status)
            )
            WHERE i.status IN :final
            """
        ).bindparams(sa.bindparam('final', expanding=True)),
        {'final': final},
    )


def upgrade():
    op.create_table('accessgrant',
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('granted_by', sa.String(), nullable=True),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('level', sa.String(), nullable=False),
    sa.Column('subject_id', sa.String(), nullable=False),
    sa.Column('subject_type', sa.String(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('subject_type', 'subject_id', 'level')
    )
    op.create_table('apitoken',
    sa.Column('client_name', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_by', sa.String(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_by', sa.String(), nullable=True),
    sa.Column('scopes', sa.JSON(), nullable=False),
    sa.Column('token_hash', sa.String(), nullable=False),
    sa.Column('user_id', sa.String(), nullable=False),
    sa.Column('user_name', sa.String(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_hash')
    )
    op.create_index(op.f('ix_apitoken_user_id'), 'apitoken', ['user_id'], unique=False)
    op.create_table('commandlog',
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('fingerprint', sa.String(), nullable=False),
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('result', sa.JSON(), nullable=True),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_index(op.f('ix_commandlog_created_at'), 'commandlog', ['created_at'], unique=False)
    op.create_table('oauthrecord',
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('data', sa.JSON(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.PrimaryKeyConstraint('key', 'kind')
    )
    op.create_index(op.f('ix_oauthrecord_expires_at'), 'oauthrecord', ['expires_at'], unique=False)
    op.create_table('serviceprofile',
    sa.Column('contacts', sa.String(), nullable=True),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('known_workarounds', sa.String(), nullable=True),
    sa.Column('links', sa.JSON(), nullable=True),
    sa.Column('logs', sa.String(), nullable=True),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('notes', sa.String(), nullable=True),
    sa.Column('release', sa.String(), nullable=True),
    sa.Column('rollback', sa.String(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_by', sa.String(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('workspacesetting',
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_by', sa.String(), nullable=True),
    sa.Column('value', sa.JSON(), nullable=True),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('incidentreminder',
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('created_by', sa.String(), nullable=True),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('incident_id', sa.Integer(), nullable=False),
    sa.Column('interval_minutes', sa.Integer(), nullable=False),
    sa.Column('key', sa.String(), nullable=False),
    sa.Column('message', sa.String(), nullable=True),
    sa.Column('next_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('once', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidentrecord.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('incident_id', 'key')
    )
    op.create_index(op.f('ix_incidentreminder_next_at'), 'incidentreminder', ['next_at'], unique=False)
    op.create_table('outboxevent',
    sa.Column('actor', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('incident_id', sa.Integer(), nullable=True),
    sa.Column('name', sa.String(), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('uid', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidentrecord.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('uid')
    )
    op.create_index(op.f('ix_outboxevent_created_at'), 'outboxevent', ['created_at'], unique=False)
    op.create_index(op.f('ix_outboxevent_incident_id'), 'outboxevent', ['incident_id'], unique=False)
    op.create_table('proposal',
    sa.Column('command', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('decided_by', sa.String(), nullable=True),
    sa.Column('decided_by_name', sa.String(), nullable=True),
    sa.Column('edited_by', sa.String(), nullable=True),
    sa.Column('edited_by_name', sa.String(), nullable=True),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('incident_id', sa.Integer(), nullable=True),
    sa.Column('message_channel', sa.String(), nullable=True),
    sa.Column('message_ts', sa.String(), nullable=True),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('proposed_by', sa.String(), nullable=True),
    sa.Column('proposed_by_client', sa.String(), nullable=True),
    sa.Column('proposed_by_kind', sa.String(), nullable=False),
    sa.Column('proposed_by_name', sa.String(), nullable=True),
    sa.Column('reason', sa.String(), nullable=True),
    sa.Column('result', sa.JSON(), nullable=True),
    sa.Column('revision', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('via', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidentrecord.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_proposal_incident_id'), 'proposal', ['incident_id'], unique=False)
    op.create_index(op.f('ix_proposal_status'), 'proposal', ['status'], unique=False)
    op.create_table('report',
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('decided_by', sa.String(), nullable=True),
    sa.Column('description', sa.String(), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('impact', sa.String(), nullable=True),
    sa.Column('incident_id', sa.Integer(), nullable=True),
    sa.Column('message_ts', sa.String(), nullable=True),
    sa.Column('message_channel', sa.String(), nullable=True),
    sa.Column('reply', sa.String(), nullable=True),
    sa.Column('reporter_client', sa.String(), nullable=True),
    sa.Column('reporter_id', sa.String(), nullable=False),
    sa.Column('reporter_name', sa.String(), nullable=True),
    sa.Column('service_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('via', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['incident_id'], ['incidentrecord.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['service_id'], ['serviceprofile.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('outboxdelivery',
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('event_id', sa.Integer(), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.String(), nullable=True),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('steps', sa.JSON(), nullable=False),
    sa.Column('subscriber', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['event_id'], ['outboxevent.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('event_id', 'subscriber')
    )
    op.create_index(op.f('ix_outboxdelivery_next_attempt_at'), 'outboxdelivery', ['next_attempt_at'], unique=False)
    op.create_index(op.f('ix_outboxdelivery_status'), 'outboxdelivery', ['status'], unique=False)
    op.add_column('incidentevent', sa.Column('actor_client', sa.String(), nullable=True))
    op.add_column('incidentevent', sa.Column('actor_id', sa.String(), nullable=True))
    op.add_column('incidentevent', sa.Column('actor_kind', sa.String(), nullable=True))
    op.add_column('incidentevent', sa.Column('approved_by', sa.String(), nullable=True))
    op.add_column('incidentevent', sa.Column('certainty', sa.String(), nullable=True))
    op.add_column('incidentevent', sa.Column('kind', sa.String(), server_default=sa.text("'event'"), nullable=False))
    op.add_column('incidentevent', sa.Column('via', sa.String(), nullable=True))
    op.add_column('incidentrecord', sa.Column('created_by', sa.String(), nullable=True))
    op.add_column('incidentrecord', sa.Column('created_by_name', sa.String(), nullable=True))
    op.add_column('incidentrecord', sa.Column('release_contacts', sa.JSON(), nullable=True))
    op.add_column('incidentrecord', sa.Column('resolved_at', sa.DateTime(), nullable=True))
    op.add_column('incidentrecord', sa.Column('restricted', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.add_column('incidentrecord', sa.Column('revision', sa.Integer(), server_default=sa.text('0'), nullable=False))
    op.add_column('incidentrecord', sa.Column('service_id', sa.Integer(), nullable=True))
    op.add_column('incidentrecord', sa.Column('workaround', sa.String(), nullable=True))
    op.add_column('incidentrecord', sa.Column('workaround_status', sa.String(), server_default=sa.text("'unknown'"), nullable=False))
    op.create_foreign_key(
        'incidentrecord_service_id_fkey', 'incidentrecord', 'serviceprofile',
        ['service_id'], ['id'], ondelete='SET NULL',
    )
    _restore_parent_keys()
    _backfill()


def downgrade():
    # Most v3 channels are private without the incident being private. Left as it is,
    # upgrading again would hide ordinary incidents.
    op.execute(
        'UPDATE incidentrecord SET has_private_channel = restricted '
        'WHERE created_by IS NOT NULL'
    )
    for table in CHILD_TABLES:
        op.drop_constraint(f'{table}_parent_fkey', table, type_='foreignkey')
    op.drop_constraint('incidentrecord_service_id_fkey', 'incidentrecord', type_='foreignkey')
    op.drop_column('incidentrecord', 'workaround_status')
    op.drop_column('incidentrecord', 'workaround')
    op.drop_column('incidentrecord', 'service_id')
    op.drop_column('incidentrecord', 'revision')
    op.drop_column('incidentrecord', 'restricted')
    op.drop_column('incidentrecord', 'resolved_at')
    op.drop_column('incidentrecord', 'release_contacts')
    op.drop_column('incidentrecord', 'created_by_name')
    op.drop_column('incidentrecord', 'created_by')
    op.drop_column('incidentevent', 'via')
    op.drop_column('incidentevent', 'kind')
    op.drop_column('incidentevent', 'certainty')
    op.drop_column('incidentevent', 'approved_by')
    op.drop_column('incidentevent', 'actor_kind')
    op.drop_column('incidentevent', 'actor_id')
    op.drop_column('incidentevent', 'actor_client')
    op.drop_index(op.f('ix_outboxdelivery_status'), table_name='outboxdelivery')
    op.drop_index(op.f('ix_outboxdelivery_next_attempt_at'), table_name='outboxdelivery')
    op.drop_table('outboxdelivery')
    op.drop_table('report')
    op.drop_index(op.f('ix_proposal_status'), table_name='proposal')
    op.drop_index(op.f('ix_proposal_incident_id'), table_name='proposal')
    op.drop_table('proposal')
    op.drop_index(op.f('ix_outboxevent_incident_id'), table_name='outboxevent')
    op.drop_index(op.f('ix_outboxevent_created_at'), table_name='outboxevent')
    op.drop_table('outboxevent')
    op.drop_index(op.f('ix_incidentreminder_next_at'), table_name='incidentreminder')
    op.drop_table('incidentreminder')
    op.drop_table('workspacesetting')
    op.drop_table('serviceprofile')
    op.drop_index(op.f('ix_oauthrecord_expires_at'), table_name='oauthrecord')
    op.drop_table('oauthrecord')
    op.drop_index(op.f('ix_commandlog_created_at'), table_name='commandlog')
    op.drop_table('commandlog')
    op.drop_index(op.f('ix_apitoken_user_id'), table_name='apitoken')
    op.drop_table('apitoken')
    op.drop_table('accessgrant')
