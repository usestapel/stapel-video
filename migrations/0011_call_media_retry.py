"""One nullable column on the calls table.

Safe while the previous release is still running against the same table: it
neither reads nor writes the column, and it accepts the NULL its inserts leave.
Adding it changes the catalogue and rewrites nothing.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video', '0010_call_party_nullable'),
    ]

    operations = [
        migrations.AddField(
            model_name='call',
            name='media_retry_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
