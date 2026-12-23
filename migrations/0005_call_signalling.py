"""Call signalling: five nullable columns on the calls table.

Safe while the previous release is still running against the same table: it
neither reads nor writes the new columns, and every one of them accepts the
NULL its inserts leave. Adding them changes the catalogue and rewrites
nothing. The ``end_reason`` change is to Python-side choices only.
"""

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video', '0004_call'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='call',
            name='answered_session',
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='call',
            name='client_call_id',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='call',
            name='peer_left_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='call',
            name='peer_left_reason',
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name='call',
            name='rung_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='call',
            name='end_reason',
            field=models.CharField(blank=True, choices=[('hangup', 'Hung up'), ('declined', 'Declined'), ('ring_timeout', 'Ring timed out'), ('remote_left', 'The other party left'), ('room_finished', 'The media room finished'), ('reconciled', 'Reconciled by the sweeper'), ('max_duration', 'Maximum duration reached'), ('provider_error', 'The video backend refused'), ('glare', 'Gave way to a call placed at the same time')], default='', max_length=16),
        ),
    ]
