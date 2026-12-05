import importlib

from django.test import TestCase

from api.models import Question, User, UserAnswer, UserRequiredQuestion

migration = importlib.import_module('api.migrations.0088_walk_order_and_marijuana_answers')


class _Apps:
    def get_model(self, app_label, model_name):
        return {
            'Question': Question,
            'User': User,
            'UserAnswer': UserAnswer,
            'UserRequiredQuestion': UserRequiredQuestion,
        }[model_name]


def question(number, name, group=''):
    return Question.objects.create(
        question_number=number,
        question_name=name,
        group_name=group or name,
        text=name,
        is_mandatory=True,
        is_approved=True,
    )


class WalkOrderNumberTests(TestCase):
    def setUp(self):
        self.marijuana = question(11, 'Marijuana')
        self.politics = question(migration.POLITICS_FROM, 'Politics')
        self.want = question(migration.WANT_KIDS_FROM, 'Want Kids')
        self.have = question(migration.HAVE_KIDS_FROM, 'Have Kids')
        self.faith = question(migration.FAITH_FROM, 'Christian', 'Faith')
        self.ideology = question(migration.IDEOLOGY_FROM, 'Left', 'Ideology')
        self.answered = User.objects.create_user('answered', email='answered@example.test')
        self.missing = User.objects.create_user('missing', email='missing@example.test')
        UserAnswer.objects.create(
            user=self.answered, question=self.marijuana, me_answer=5, looking_for_answer=5,
        )
        self.politics_answer = UserAnswer.objects.create(
            user=self.missing, question=self.politics, me_answer=2, looking_for_answer=4,
        )

    def test_renumbers_in_walk_order_and_fills_marijuana(self):
        migration.reorder(_Apps(), None)
        migration.backfill_marijuana(_Apps(), None)

        for row, number in (
            (self.faith, migration.FAITH_TO),
            (self.politics, migration.POLITICS_TO),
            (self.ideology, migration.IDEOLOGY_TO),
            (self.want, migration.WANT_KIDS_TO),
            (self.have, migration.HAVE_KIDS_TO),
        ):
            row.refresh_from_db()
            self.assertEqual(row.question_number, number)

        self.politics_answer.refresh_from_db()
        self.assertEqual(self.politics_answer.question_id, self.politics.id)
        self.assertEqual(self.politics_answer.me_answer, 2)

        kept = UserAnswer.objects.get(user=self.answered, question=self.marijuana)
        self.assertEqual(kept.me_answer, 5)
        filled = UserAnswer.objects.get(user=self.missing, question=self.marijuana)
        self.assertEqual(filled.me_answer, migration.NEVER)
        self.assertTrue(filled.looking_for_open_to_all)
        self.assertTrue(
            UserRequiredQuestion.objects.filter(user=self.missing, question=self.marijuana).exists()
        )

        migration.reorder(_Apps(), None)
        migration.backfill_marijuana(_Apps(), None)
        self.faith.refresh_from_db()
        self.assertEqual(self.faith.question_number, migration.FAITH_TO)
        self.assertEqual(UserAnswer.objects.filter(user=self.answered, question=self.marijuana).count(), 1)
        self.assertEqual(UserAnswer.objects.filter(user=self.missing, question=self.marijuana).count(), 1)

    def test_leaves_a_database_alone_when_the_old_block_is_absent(self):
        self.politics.delete()
        migration.reorder(_Apps(), None)
        self.faith.refresh_from_db()
        self.assertEqual(self.faith.question_number, migration.FAITH_FROM)
