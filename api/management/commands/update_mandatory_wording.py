"""Bring the stored wording of the mandatory questions in line with the app.

The question pages read their wording from the frontend's `mandatoryQuestions.ts`. The stored
text is what the feed, notifications and the admin question editor show, so it has to match.

Reports what would change; pass --commit to write. Idempotent.
"""

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import transaction

from api import mandatory_questions as mq
from api.models import Question, QuestionAnswer

TEXTS = {
    mq.FEMALE: 'How much does the female gender reflect your identity?',
    mq.MALE: 'How much does the male gender reflect your identity?',
    mq.POLITICS: 'How politically engaged are you?',
    mq.WANT_KIDS: 'Do you want children?',
}
GROUP_TEXTS = {
    mq.RELATIONSHIP: 'What kinds of relationships are you looking for?',
}
ANSWER_TEXTS = {
    mq.POLITICS: {'1': 'Uninvolved', '2': 'Interested', '3': 'Engaged', '4': 'Active', '5': 'Dedicated'},
    mq.WANT_KIDS: {'5': 'Certain'},
}


class Command(BaseCommand):
    help = 'Update the stored wording of the mandatory questions.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true', help='Write the changes.')

    def handle(self, *args, **options):
        changes = []
        for field, wording in (('text', TEXTS), ('group_name_text', GROUP_TEXTS)):
            for question in Question.objects.filter(question_number__in=wording, is_mandatory=True):
                changes.append((question, field, wording[question.question_number]))
        for number, labels in ANSWER_TEXTS.items():
            for answer in QuestionAnswer.objects.filter(
                question__question_number=number, question__is_mandatory=True, value__in=labels,
            ):
                changes.append((answer, 'answer_text', labels[answer.value]))
        changes = [change for change in changes if getattr(change[0], change[1]) != change[2]]

        for row, field, wording in changes:
            self.stdout.write(f'  {field}: {getattr(row, field)!r} -> {wording!r}')
        if not options['commit']:
            self.stdout.write(f'Dry run: {len(changes)} change(s). Pass --commit to write them.')
            return
        with transaction.atomic():
            for row, field, wording in changes:
                setattr(row, field, wording)
                row.save(update_fields=[field, 'updated_at'])
        cache.delete('questions_metadata_v2')
        self.stdout.write(self.style.SUCCESS(f'Updated {len(changes)} row(s).'))
