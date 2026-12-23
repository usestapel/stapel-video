"""A one-row table: when the media server's webhooks last arrived.

New and empty; the row is created by the first event that needs it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video', '0007_call_media_closed'),
    ]

    operations = [
        migrations.CreateModel(
            name='WebhookHealth',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('last_accepted_at', models.DateTimeField(blank=True, null=True)),
                ('last_rejected_at', models.DateTimeField(blank=True, null=True)),
                ('rejected_count', models.PositiveBigIntegerField(default=0)),
                ('last_grant_at', models.DateTimeField(blank=True, null=True)),
                ('waiting_since', models.DateTimeField(blank=True, null=True)),
            ],
        ),
    ]
