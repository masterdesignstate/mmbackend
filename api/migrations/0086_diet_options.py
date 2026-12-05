from django.db import migrations
from django.db.models import Max


def add_options(apps, schema_editor):
    from api.mandatory_questions import DIET

    Question = apps.get_model('api', 'Question')
    Answer = apps.get_model('api', 'QuestionAnswer')
    rows = Question.objects.filter(question_number=DIET)
    template = rows.filter(question_name='Vegetarian').first() or rows.first()
    if not template:
        return
    next_group = (rows.aggregate(last=Max('group_number'))['last'] or 0) + 1
    for name in ('Mediterranean', 'Carnivore'):
        if rows.filter(question_name=name).exists():
            continue
        question = Question.objects.create(
            question_number=DIET,
            question_name=name,
            question_type=template.question_type,
            group_number=next_group,
            group_name=template.group_name,
            group_name_text=template.group_name_text,
            is_mandatory=template.is_mandatory,
            is_approved=True,
            is_disabled=False,
            skip_me=template.skip_me,
            skip_looking_for=template.skip_looking_for,
            open_to_all_looking_for=template.open_to_all_looking_for,
            text=f'Do you identify as {name.lower()}?',
        )
        question.tags.set(template.tags.all())
        for label in Answer.objects.filter(question=template):
            Answer.objects.create(
                question=question, value=label.value, answer_text=label.answer_text, order=label.order,
            )
        next_group += 1


class Migration(migrations.Migration):
    dependencies = [('api', '0085_editor_selection_and_notes')]
    operations = [migrations.RunPython(add_options, migrations.RunPython.noop)]
