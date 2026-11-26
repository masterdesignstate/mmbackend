from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('api', '0081_ethnicity_option_to_what_extent')]

    operations = [
        migrations.AddField(
            model_name='user',
            name='terms_and_privacy_accepted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='user',
            name='allow_excluded_search',
            field=models.BooleanField(default=False),
        ),
    ]
