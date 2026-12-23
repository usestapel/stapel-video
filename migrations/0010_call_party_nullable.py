"""A call outlives the account of one of its parties: both references may be NULL.

On PostgreSQL this is ``ALTER COLUMN ... DROP NOT NULL``, twice, and nothing else. It
takes an ``ACCESS EXCLUSIVE`` lock on ``video_call`` until the migration commits:
milliseconds, for only the catalogue changes and no row is read. The users table is
not locked and the foreign keys stay as they are. (Django's own ``AlterField`` drops
and re-creates both, which locks the users table and checks every call.)

The lock first waits for the transactions that are using ``video_call``, and every
later query on that table queues behind it. With a ``lock_timeout`` the migration
gives up instead, and can be run again.

Going back reads the whole table under the same lock, and works only while no call
has lost a party. Safe while the previous release is still running: it writes both.
"""

from django.conf import settings
from django.db import migrations, models

import stapel_video.calls.models


class DropNotNull(migrations.AlterField):
    """``AlterField`` for a column that only becomes nullable, which on PostgreSQL
    leaves its foreign key alone. Other databases get the ordinary one."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)
            return
        self._alter("DROP", app_label, schema_editor, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)
            return
        self._alter("SET", app_label, schema_editor, to_state)

    def _alter(self, action, app_label, schema_editor, state):
        model = state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            table = schema_editor.quote_name(model._meta.db_table)
            column = schema_editor.quote_name(model._meta.get_field(self.name).column)
            schema_editor.execute(
                f"ALTER TABLE {table} ALTER COLUMN {column} {action} NOT NULL"
            )


CALLEE = {
    "model_name": "call",
    "name": "callee",
    "field": models.ForeignKey(blank=True, null=True, on_delete=stapel_video.calls.models.forget_deleted_party, related_name='video_calls_received', to=settings.AUTH_USER_MODEL),
}
CALLER = {
    "model_name": "call",
    "name": "caller",
    "field": models.ForeignKey(blank=True, null=True, on_delete=stapel_video.calls.models.forget_deleted_party, related_name='video_calls_made', to=settings.AUTH_USER_MODEL),
}


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('video', '0009_room_provider_ref_index'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(**CALLEE), migrations.AlterField(**CALLER),
            ],
            database_operations=[DropNotNull(**CALLEE), DropNotNull(**CALLER)],
        ),
    ]
