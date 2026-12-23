"""A call outlives the account of one of its parties: both references may be NULL.

On PostgreSQL this is ``DROP NOT NULL`` on two columns: a brief lock, nothing is
rewritten. Safe while the previous release is still running: it writes both. It
goes back only while no call has lost a party.
"""

from django.conf import settings
from django.db import migrations, models

import stapel_video.calls.models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('video', '0009_room_provider_ref_index'),
    ]

    operations = [
        migrations.AlterField(
            model_name='call',
            name='callee',
            field=models.ForeignKey(blank=True, null=True, on_delete=stapel_video.calls.models.forget_deleted_party, related_name='video_calls_received', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name='call',
            name='caller',
            field=models.ForeignKey(blank=True, null=True, on_delete=stapel_video.calls.models.forget_deleted_party, related_name='video_calls_made', to=settings.AUTH_USER_MODEL),
        ),
    ]
