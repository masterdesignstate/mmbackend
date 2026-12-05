"""Number Faith and Ideology in walk order, and answer marijuana for existing accounts.

The list already walks Faith after Religion and Ideology after Politics. Their
stored numbers still said 16 and 17. Faith becomes 13, Politics 14, Ideology 15,
Want Kids 16 and Have Kids 17. Answer rows stay on the same questions.

Accounts with no marijuana answer get Never, open to any match, so the new
mandatory question does not lock them out of the app.
"""

from django.db import migrations
from django.db.models import Count, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce


# Numbers before this migration. Frozen so a later constant change cannot
# renumber a database that has already applied it.
FAITH_FROM = 16
POLITICS_FROM = 13
IDEOLOGY_FROM = 17
WANT_KIDS_FROM = 14
HAVE_KIDS_FROM = 15

FAITH_TO = 13
POLITICS_TO = 14
IDEOLOGY_TO = 15
WANT_KIDS_TO = 16
HAVE_KIDS_TO = 17

NEVER = 1
OPEN_TO_ALL = 6
IMPORTANCE = 3


def _ids(Question, number, **lookup):
    return list(Question.objects.filter(question_number=number, **lookup).values_list('pk', flat=True))


def _assign(Question, pks, number):
    if pks:
        Question.objects.filter(pk__in=pks).update(question_number=number)


def reorder(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    if Question.objects.filter(question_number=FAITH_TO, group_name='Faith').exists():
        return
    faith = _ids(Question, FAITH_FROM, group_name='Faith')
    politics = _ids(Question, POLITICS_FROM, question_name='Politics')
    ideology = _ids(Question, IDEOLOGY_FROM, group_name='Ideology')
    want_kids = _ids(Question, WANT_KIDS_FROM, question_name='Want Kids')
    have_kids = _ids(Question, HAVE_KIDS_FROM, question_name='Have Kids')
    if not (faith and politics and ideology and want_kids and have_kids):
        return
    _assign(Question, faith, FAITH_TO)
    _assign(Question, politics, POLITICS_TO)
    _assign(Question, ideology, IDEOLOGY_TO)
    _assign(Question, want_kids, WANT_KIDS_TO)
    _assign(Question, have_kids, HAVE_KIDS_TO)


def restore_order(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    if not Question.objects.filter(question_number=FAITH_TO, group_name='Faith').exists():
        return
    faith = _ids(Question, FAITH_TO, group_name='Faith')
    politics = _ids(Question, POLITICS_TO, question_name='Politics')
    ideology = _ids(Question, IDEOLOGY_TO, group_name='Ideology')
    want_kids = _ids(Question, WANT_KIDS_TO, question_name='Want Kids')
    have_kids = _ids(Question, HAVE_KIDS_TO, question_name='Have Kids')
    _assign(Question, faith, FAITH_FROM)
    _assign(Question, politics, POLITICS_FROM)
    _assign(Question, ideology, IDEOLOGY_FROM)
    _assign(Question, want_kids, WANT_KIDS_FROM)
    _assign(Question, have_kids, HAVE_KIDS_FROM)


def backfill_marijuana(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    User = apps.get_model('api', 'User')
    UserAnswer = apps.get_model('api', 'UserAnswer')
    UserRequiredQuestion = apps.get_model('api', 'UserRequiredQuestion')

    marijuana = Question.objects.filter(question_name='Marijuana').first()
    if not marijuana:
        return
    missing = list(
        User.objects.exclude(answers__question=marijuana).values_list('pk', flat=True)
    )
    if not missing:
        return
    UserAnswer.objects.bulk_create(
        [
            UserAnswer(
                user_id=user_id,
                question=marijuana,
                me_answer=NEVER,
                me_open_to_all=False,
                me_importance=IMPORTANCE,
                me_share=True,
                me_note='',
                looking_for_answer=OPEN_TO_ALL,
                looking_for_open_to_all=True,
                looking_for_importance=IMPORTANCE,
                looking_for_share=True,
                match_selected=False,
                excluded_answer_values=[],
            )
            for user_id in missing
        ],
        batch_size=500,
    )
    UserRequiredQuestion.objects.bulk_create(
        [UserRequiredQuestion(user_id=user_id, question=marijuana) for user_id in missing],
        batch_size=500,
        ignore_conflicts=True,
    )
    totals = UserAnswer.objects.filter(user=OuterRef('pk')).values('user').annotate(total=Count('id')).values('total')
    User.objects.filter(pk__in=missing).update(
        questions_answered_count=Coalesce(Subquery(totals), Value(0))
    )


def remove_backfill(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    UserAnswer = apps.get_model('api', 'UserAnswer')
    UserRequiredQuestion = apps.get_model('api', 'UserRequiredQuestion')
    marijuana = Question.objects.filter(question_name='Marijuana').first()
    if not marijuana:
        return
    defaults = UserAnswer.objects.filter(
        question=marijuana,
        me_answer=NEVER,
        looking_for_answer=OPEN_TO_ALL,
        looking_for_open_to_all=True,
        me_importance=IMPORTANCE,
        match_selected=False,
        me_note='',
    )
    user_ids = list(defaults.values_list('user_id', flat=True))
    defaults.delete()
    UserRequiredQuestion.objects.filter(question=marijuana, user_id__in=user_ids).delete()


class Migration(migrations.Migration):
    dependencies = [('api', '0087_marijuana_question')]
    operations = [
        migrations.RunPython(reorder, restore_order),
        migrations.RunPython(backfill_marijuana, remove_backfill),
    ]
