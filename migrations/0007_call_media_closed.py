"""Two nullable columns on the calls table.

Safe while the previous release is still running against the same table: it
neither reads nor writes them, and both accept the NULL its inserts leave. Adding
them changes the catalogue and rewrites nothing.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video', '0006_call_client_id_unique'),
    ]

    operations = [
        migrations.AddField(
            model_name='call',
            name='caller_session',
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='call',
            name='media_closed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
