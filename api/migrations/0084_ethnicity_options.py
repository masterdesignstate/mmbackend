from django.db import migrations
from django.db.models import Max


def add_options(apps, schema_editor):
    Question = apps.get_model('api', 'Question')
    Answer = apps.get_model('api', 'QuestionAnswer')
    rows = Question.objects.filter(question_number=4)
    template = rows.filter(question_name='White').first() or rows.first()
    if not template:
        return
    renamed = rows.filter(question_name='Multiracial').first()
    if renamed and not rows.filter(question_name='Central Asian').exists():
        renamed.question_name = 'Central Asian'
        renamed.text = 'To what extent does Central Asian describe you?'
        renamed.save(update_fields=['question_name', 'text'])
    next_group = (rows.aggregate(last=Max('group_number'))['last'] or 0) + 1
    for name in ('African', 'Central Asian', 'East Asian', 'Middle Eastern', 'Pacific Islander',
                 'South Asian', 'Southeast Asian'):
        if rows.filter(question_name=name).exists():
            continue
        question = Question.objects.create(
            question_number=4, question_name=name, question_type='grouped', group_number=next_group,
            group_name=template.group_name, group_name_text=template.group_name_text,
            is_mandatory=True, is_approved=True, open_to_all_looking_for=True,
            text=f'To what extent does {name} describe you?',
        )
        question.tags.set(template.tags.all())
        for label in Answer.objects.filter(question=template):
            Answer.objects.create(question=question, value=label.value, answer_text=label.answer_text, order=label.order)
        next_group += 1


class Migration(migrations.Migration):
    dependencies = [('api', '0083_match_preference')]
    operations = [migrations.RunPython(add_options, migrations.RunPython.noop)]
