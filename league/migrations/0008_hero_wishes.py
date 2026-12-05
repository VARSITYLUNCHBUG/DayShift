# The hero_wishes table: each player's ranked hero preferences in a match.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('league', '0007_captain_checkin_mode'),
    ]

    operations = [
        migrations.CreateModel(
            name='HeroWish',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('rank', models.PositiveSmallIntegerField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('champion', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='league.champion')),
                ('match', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='wishes', to='league.match')),
                ('player', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='wishes', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'db_table': 'hero_wishes',
                'ordering': ('match', 'player', 'rank'),
                'constraints': [models.UniqueConstraint(fields=('match', 'player', 'rank'), name='uniq_wish_rank'), models.UniqueConstraint(fields=('match', 'player', 'champion'), name='uniq_wish_champion'), models.CheckConstraint(condition=models.Q(('rank__gte', 1), ('rank__lte', 3)), name='wish_rank_range')],
            },
        ),
    ]
