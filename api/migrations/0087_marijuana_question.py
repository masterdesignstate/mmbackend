"""Insert Marijuana after Vape and shift every later question number up by one.

Vape stays 10. Marijuana takes 11, which Religion held when this migration was
written. Answer rows stay on their question ids; only ``question_number`` moves.
The new question copies Vape's frequency answers.
"""

from django.db import migrations
from django.db.models import F


# Religion's number before this insertion. Frozen here so a later constant change
# cannot renumber a database that has already applied this migration.
INSERT_AT = 11


def add_marijuana(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    Answer = apps.get_model('api', 'QuestionAnswer')
    Counter = apps.get_model('api', 'QuestionNumberCounter')

    if Question.objects.filter(question_number=INSERT_AT, question_name='Marijuana').exists():
        return
    template = Question.objects.filter(question_name='Vape').first()
    if not template:
        return

    Question.objects.filter(question_number__gte=INSERT_AT).update(question_number=F('question_number') + 1)
    Counter.objects.filter(pk=1).update(last_number=F('last_number') + 1)

    question = Question.objects.create(
        question_number=INSERT_AT,
        question_name='Marijuana',
        question_type=template.question_type,
        group_name='Marijuana',
        group_name_text='',
        is_mandatory=True,
        is_approved=True,
        is_disabled=False,
        is_required_for_match=template.is_required_for_match,
        skip_me=template.skip_me,
        skip_looking_for=template.skip_looking_for,
        open_to_all_me=template.open_to_all_me,
        open_to_all_looking_for=template.open_to_all_looking_for,
        text='How often do you smoke marijuana?',
    )
    question.tags.set(template.tags.all())
    for label in Answer.objects.filter(question=template):
        Answer.objects.create(
            question=question, value=label.value, answer_text=label.answer_text, order=label.order,
        )


def remove_marijuana(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    Counter = apps.get_model('api', 'QuestionNumberCounter')
    removed, _ = Question.objects.filter(question_number=INSERT_AT, question_name='Marijuana').delete()
    if not removed:
        return
    Question.objects.filter(question_number__gt=INSERT_AT).update(question_number=F('question_number') - 1)
    Counter.objects.filter(pk=1, last_number__gt=0).update(last_number=F('last_number') - 1)


class Migration(migrations.Migration):
    dependencies = [('api', '0086_diet_options')]
    operations = [migrations.RunPython(add_marijuana, remove_marijuana)]
