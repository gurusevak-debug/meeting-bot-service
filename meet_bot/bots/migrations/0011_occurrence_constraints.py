# Occurrence constraints (post-meeting-llm-transcript task 1.2). Needs 0010 to have filled
# meeting_key and ended duplicate ACTIVE rows first.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bots', '0010_backfill_occurrences'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='meeting',
            constraint=models.UniqueConstraint(condition=models.Q(('state', 'active')),
                                               fields=('meeting_key',),
                                               name='one_active_occurrence_per_key'),
        ),
        migrations.AddConstraint(
            model_name='meeting',
            constraint=models.UniqueConstraint(
                fields=('meeting_key', 'occurrence_date', 'occurrence_index'),
                name='unique_occurrence_index'),
        ),
    ]
