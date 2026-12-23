"""An index on ``Room.provider_room_ref``, without locking the table.

The admission check looks a room up by it on every media connection. PostgreSQL
builds the index ``CONCURRENTLY``: reads and writes go on meanwhile, and the
build waits for transactions that are already open. That cannot run inside a
transaction, hence ``atomic = False``. An interrupted build leaves an invalid
index behind, which running the migration again replaces.
"""

from django.db import migrations, models


class AddIndexConcurrently(migrations.AddIndex):
    """``AddIndex`` that does not block writes on PostgreSQL. Other databases get
    the ordinary one."""

    atomic = False

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)
            return
        model = to_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)
            schema_editor.add_index(model, self.index, concurrently=True)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)
            return
        model = from_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('video', '0008_webhook_health'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='room',
            index=models.Index(fields=['provider_room_ref'], name='video_room_provider_ref'),
        ),
    ]
