# Occurrence schema (post-meeting-llm-transcript task 1.2). Every new column is nullable or
# defaulted; the data is filled by 0010 and the constraints are added by 0011.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

END_REASON_CHOICES = [
    ('never_admitted', 'Never admitted'), ('meeting_ended', 'Meeting ended'),
    ('connection_lost', 'Connection lost'), ('alone', 'Alone in the meeting'),
    ('max_duration', 'Max duration reached'), ('stopped', 'Stopped'), ('error', 'Error'),
    ('lost_heartbeat', 'Lost heartbeat'),
]


class Migration(migrations.Migration):

    dependencies = [
        ('bots', '0008_recording'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # ---- Meeting -----------------------------------------------------------------
        migrations.AddField(
            model_name='meeting', name='meeting_key',
            field=models.CharField(blank=True, db_index=True, default='', max_length=128),
        ),
        migrations.AddField(
            model_name='meeting', name='occurrence_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='meeting', name='occurrence_index',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='meeting', name='title',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
        migrations.AddField(
            model_name='meeting', name='started_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='meeting', name='reopen_count',
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='meeting', name='post_process',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='meeting', name='options',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='meeting', name='flags',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='meeting', name='evidence_hold',
            field=models.BooleanField(default=True),
        ),
        migrations.AddIndex(
            model_name='meeting',
            index=models.Index(fields=['meeting_key', '-created_at'],
                               name='bots_meeting_key_created'),
        ),
        # ---- Bot ---------------------------------------------------------------------
        migrations.AddField(
            model_name='bot', name='end_reason',
            field=models.CharField(blank=True, choices=END_REASON_CHOICES, default='',
                                   max_length=24),
        ),
        migrations.AddField(
            model_name='bot', name='promoted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='bot', name='demoted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        # ---- Recording ---------------------------------------------------------------
        migrations.AddField(
            model_name='recording', name='host',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='recording', name='timing_version',
            field=models.PositiveSmallIntegerField(default=2),
        ),
        migrations.AddField(
            model_name='recording', name='includes_bot_audio',
            field=models.BooleanField(default=False),
        ),
        # ---- MeetingAuditLog ---------------------------------------------------------
        migrations.CreateModel(
            name='MeetingAuditLog',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name='ID')),
                ('action', models.CharField(max_length=64)),
                ('detail', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('meeting', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name='audit_logs', to='bots.meeting')),
                ('user', models.ForeignKey(blank=True, null=True,
                                           on_delete=django.db.models.deletion.SET_NULL,
                                           related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['created_at', 'id']},
        ),
    ]
