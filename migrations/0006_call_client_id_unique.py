"""One call per ``client_call_id`` and caller, without locking the table.

PostgreSQL builds the partial unique index ``CONCURRENTLY``: reads and writes go
on meanwhile, and the build waits for transactions that are already open. That
cannot run inside a transaction, hence ``atomic = False``. An interrupted build
leaves an invalid index behind, which running the migration again replaces.

Safe while the previous release is still running: it writes no
``client_call_id``, and the index covers only rows that have one.
"""

from django.db import migrations, models


class AddUniqueConstraintConcurrently(migrations.AddConstraint):
    """``AddConstraint`` for a partial unique constraint, which PostgreSQL
    stores as a plain unique index. Other databases get the ordinary one."""

    atomic = False

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)
            return
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        create = str(self.constraint.create_sql(model, schema_editor))
        prefix = "CREATE UNIQUE INDEX "
        if not create.startswith(prefix):
            raise ValueError(f"not a partial unique constraint: {create}")
        self._drop(schema_editor)
        schema_editor.execute(
            create.replace(prefix, prefix + "CONCURRENTLY ", 1), params=None
        )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)
            return
        model = to_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            self._drop(schema_editor)

    def _drop(self, schema_editor):
        name = schema_editor.quote_name(self.constraint.name)
        schema_editor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('video', '0005_call_signalling'),
    ]

    operations = [
        AddUniqueConstraintConcurrently(
            model_name='call',
            constraint=models.UniqueConstraint(condition=models.Q(('client_call_id__isnull', False)), fields=('caller', 'client_call_id'), name='video_call_uniq_client_id'),
        ),
    ]
