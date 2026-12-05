import importlib

from django.test import TestCase

from api.models import Question, QuestionAnswer, QuestionNumberCounter, User, UserAnswer

migration = importlib.import_module('api.migrations.0087_marijuana_question')
INSERT_AT = migration.INSERT_AT
add_marijuana = migration.add_marijuana


class _Apps:
    def get_model(self, app_label, model_name):
        return {
            'Question': Question,
            'QuestionAnswer': QuestionAnswer,
            'QuestionNumberCounter': QuestionNumberCounter,
        }[model_name]


class MarijuanaQuestionTests(TestCase):
    def setUp(self):
        QuestionNumberCounter.objects.update_or_create(id=1, defaults={'last_number': 40})
        self.vape = Question.objects.create(
            question_number=10, question_name='Vape', question_type='basic',
            group_name='Vape', text='How often do you vape?',
            is_mandatory=True, is_approved=True, open_to_all_looking_for=True,
        )
        for order, (value, label) in enumerate(
            [('1', 'NEVER'), ('2', 'RARELY'), ('3', 'SOMETIMES'), ('4', 'REGULARLY'), ('5', 'DAILY')],
            start=1,
        ):
            QuestionAnswer.objects.create(question=self.vape, value=value, answer_text=label, order=order)
        self.religion = Question.objects.create(
            question_number=INSERT_AT, question_name='Religion', text='How often do you practice religion?',
            is_mandatory=True, is_approved=True,
        )
        self.optional = Question.objects.create(
            question_number=17, question_name='Horses', text='Do you like horses?',
            is_mandatory=False, is_approved=True,
        )
        self.user = User.objects.create_user('smoker', email='smoker@example.test')
        self.answer = UserAnswer.objects.create(
            user=self.user, question=self.religion, me_answer=4, looking_for_answer=2,
        )

    def test_inserts_marijuana_and_keeps_existing_answers(self):
        add_marijuana(_Apps(), None)

        self.vape.refresh_from_db()
        self.religion.refresh_from_db()
        self.optional.refresh_from_db()
        self.answer.refresh_from_db()
        marijuana = Question.objects.get(question_name='Marijuana')

        self.assertEqual(self.vape.question_number, 10)
        self.assertEqual(marijuana.question_number, INSERT_AT)
        self.assertEqual(marijuana.text, 'How often do you smoke marijuana?')
        self.assertTrue(marijuana.is_mandatory)
        self.assertEqual(self.religion.question_number, INSERT_AT + 1)
        self.assertEqual(self.optional.question_number, 18)
        self.assertEqual(self.answer.question_id, self.religion.id)
        self.assertEqual(self.answer.me_answer, 4)
        self.assertEqual(
            list(marijuana.answers.order_by('order').values_list('value', 'answer_text')),
            list(self.vape.answers.order_by('order').values_list('value', 'answer_text')),
        )
        self.assertEqual(QuestionNumberCounter.objects.get(pk=1).last_number, 41)

        add_marijuana(_Apps(), None)
        self.religion.refresh_from_db()
        self.assertEqual(self.religion.question_number, INSERT_AT + 1)
        self.assertEqual(Question.objects.filter(question_name='Marijuana').count(), 1)

    def test_leaves_numbers_alone_when_vape_is_missing(self):
        self.vape.delete()
        add_marijuana(_Apps(), None)
        self.religion.refresh_from_db()
        self.assertEqual(self.religion.question_number, INSERT_AT)
        self.assertFalse(Question.objects.filter(question_name='Marijuana').exists())
