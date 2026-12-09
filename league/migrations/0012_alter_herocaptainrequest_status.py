from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('league', '0011_captainrequest_heropreference_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='herocaptainrequest',
            name='status',
            field=models.CharField(choices=[('pending', "Waiting for the team's leader"), ('approved', 'Approved'), ('declined', 'Declined'), ('lapsed', 'Lapsed'), ('revoked', 'Taken back')], default='pending', max_length=8),
        ),
    ]
