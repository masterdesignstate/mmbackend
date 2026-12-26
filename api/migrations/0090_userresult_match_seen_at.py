from django.db import migrations, models
from django.db.models import Exists, OuterRef
from django.utils import timezone


def mark_existing_matches_seen(apps, schema_editor):
    """Which matches people have already seen was only ever stored in their browsers. Treat every
    match that exists today as seen, or everyone would get all their old pop-ups once more."""
    UserResult = apps.get_model("api", "UserResult")
    like_back = UserResult.objects.filter(
        user=OuterRef("result_user"), result_user=OuterRef("user"), tag="like",
    )
    UserResult.objects.filter(Exists(like_back), tag="like").update(match_seen_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0089_user_ideal_match_questions"),
    ]

    operations = [
        migrations.AddField(
            model_name="userresult",
            name="match_seen_at",
            field=models.DateTimeField(
                blank=True,
                help_text="On a 'like': when `user` was shown the match pop-up for this pair. Kept here, not in the browser, so it shows once per match on any device.",
                null=True,
            ),
        ),
        migrations.RunPython(mark_existing_matches_seen, migrations.RunPython.noop),
    ]
