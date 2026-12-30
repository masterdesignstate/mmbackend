from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from . import mandatory_questions as mq
from .models import FeedActivity, MatchPreference, Question, QuestionAnswer, User, UserAnswer, UserRequiredQuestion
from .views import _incomplete_onboarding_users, _match_excluded_user_ids


class QuestionEditorTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user('editor', email='editor@example.test')
        self.client.force_login(self.user)
        self.one = self.question(4, 'Black')
        self.two = self.question(4, 'White')
        self.optional = self.question(20, 'Optional')

    def question(self, number, name):
        question = Question.objects.create(question_number=number, question_name=name, text=name,
                                           is_mandatory=number <= mq.LAST_MANDATORY_QUESTION_NUMBER, is_approved=True)
        for value in range(1, 6):
            QuestionAnswer.objects.create(question=question, value=str(value), answer_text=str(value))
        return question

    def save(self, number, edits):
        return self.client.put(f'/api/question-editor/{number}/',
                               {'edits': {str(q.pk): fields for q, fields in edits.items()}}, format='json')

    def filters(self, edits):
        return self.client.put('/api/users/results_filters/',
                               {'filters': {}, 'match_ranges': {str(q.pk): v for q, v in edits.items()}}, format='json')

    def test_match_only_range_excludes_directionally_without_creating_me_or_completing(self):
        target = User.objects.create_user('other', email='other@example.test')
        UserAnswer.objects.create(user=target, question=self.one, me_answer=1, looking_for_answer=4)
        self.assertEqual(self.filters({self.one: [3, 5]}).status_code, 200)
        self.assertFalse(UserAnswer.objects.filter(user=self.user).exists())
        self.assertIn(self.user.pk, _match_excluded_user_ids(target, target=self.user, incoming_only=True))
        self.assertNotIn(target.pk, _match_excluded_user_ids(self.user, target=target, incoming_only=True))
        self.assertIn(target.pk, _match_excluded_user_ids(self.user, target=target))
        self.assertEqual(self.filters({self.one: [3, 3]}).status_code, 200)
        self.assertNotIn(self.user.pk, _match_excluded_user_ids(target, target=self.user, incoming_only=True))
        self.assertEqual(self.filters({self.one: None}).status_code, 200)
        self.assertFalse(MatchPreference.objects.filter(user=self.user).exists())

    def test_narrows_is_false_once_the_range_is_dragged_to_the_full_scale(self):
        UserAnswer.objects.create(user=self.user, question=self.optional, me_answer=3, looking_for_answer=3)
        row = lambda: self.client.get('/api/question-editor/20/').json()[0]
        self.assertEqual(self.filters({self.optional: [3, 5]}).status_code, 200)
        self.assertTrue(row()['narrows'])
        first, last = row()['stops'][0], row()['stops'][-1]
        self.assertEqual(self.filters({self.optional: [first, last]}).status_code, 200)
        self.assertTrue(row()['active'])
        self.assertFalse(row()['narrows'])
        self.assertTrue(UserAnswer.objects.get(user=self.user, question=self.optional).looking_for_open_to_all)

    def test_ideal_match_panel_list_is_separate_from_the_answer(self):
        UserAnswer.objects.create(user=self.user, question=self.optional, me_answer=3, looking_for_answer=3)
        row = lambda: self.client.get('/api/question-editor/20/').json()[0]
        self.assertEqual(self.filters({self.optional: [3, 5]}).status_code, 200)
        self.assertFalse(row()['onPanel'])  # the section starts empty
        before = MatchPreference.objects.get(user=self.user, question=self.optional)
        response = self.client.put('/api/users/results_filters/', {'filters': {}, 'ideal_match_questions': []}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(row()['onPanel'])
        after = MatchPreference.objects.get(user=self.user, question=self.optional)
        self.assertEqual((after.minimum, after.maximum), (before.minimum, before.maximum))
        self.client.put('/api/users/results_filters/',
                        {'filters': {}, 'ideal_match_questions': [str(self.optional.pk)] * 2}, format='json')
        self.user.refresh_from_db()
        self.assertEqual(self.user.ideal_match_questions, [str(self.optional.pk)])
        self.assertTrue(row()['onPanel'])
        bad = self.client.put('/api/users/results_filters/', {'filters': {}, 'ideal_match_questions': ['x']}, format='json')
        self.assertEqual(bad.status_code, 400)

    def test_editor_preserves_independent_chips_and_importance(self):
        self.assertEqual(self.save(4, {self.one: {'me': 5}, self.two: {'span': [2, 4], 'importance': 4}}).status_code, 204)
        data = {q['name']: q for q in self.client.get('/api/question-editor/4/').json()}
        self.assertIsNone(data['Black']['span'])
        self.assertIsNone(data['White']['me'])
        self.assertEqual(data['White']['span'], [2, 4])
        self.assertEqual(data['White']['importance'], 4)
        self.assertEqual(self.save(4, {self.two: {'me': 3, 'importance': 4}}).status_code, 204)
        answer = UserAnswer.objects.get(user=self.user, question=self.two)
        self.assertEqual(answer.excluded_answer_values, [1, 5])
        self.assertEqual(answer.looking_for_answer, 3)

    def test_atomic_invalid_change_and_mandatory_last_answer(self):
        response = self.save(4, {self.one: {'me': 4}, self.two: {'span': [3, 7]}})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(UserAnswer.objects.filter(user=self.user).exists())
        self.assertEqual(self.save(4, {self.one: {'me': 2}}).status_code, 204)
        self.assertEqual(self.save(4, {self.one: {'me': None}}).status_code, 400)
        self.assertTrue(UserAnswer.objects.filter(user=self.user, question=self.one).exists())

    def test_edit_keeps_legacy_exclusions_and_separate_importance(self):
        a = UserAnswer.objects.create(user=self.user, question=self.optional, me_answer=5, looking_for_answer=3,
                                      looking_for_importance=2, me_importance=5, excluded_answer_values=[2, 4])
        self.assertEqual(self.save(20, {self.optional: {'note': 'New note'}}).status_code, 204)
        a.refresh_from_db()
        self.assertEqual((a.me_importance, a.looking_for_importance, a.excluded_answer_values), (5, 2, [2, 4]))
        self.assertEqual(self.filters({self.optional: [2, 4]}).status_code, 200)
        self.assertEqual(self.filters({self.optional: None}).status_code, 200)
        a.refresh_from_db()
        self.assertEqual((a.me_answer, a.me_note, a.me_importance), (5, 'New note', 5))
        self.assertTrue(a.looking_for_open_to_all)
        self.assertFalse(a.excluded_answer_values)

    def test_gender_counts_as_one_and_owner_is_session_bound(self):
        female = self.question(mq.FEMALE, 'Female')
        self.question(mq.MALE, 'Male')
        self.assertEqual(self.save(mq.MALE, {female: {'me': 2}}).status_code, 400)
        self.assertEqual(self.save(mq.FEMALE, {female: {'me': 2}}).status_code, 204)
        self.assertEqual([row['name'] for row in self.client.get(f'/api/question-editor/{mq.FEMALE}/').json()], ['Female'])
        self.assertEqual(self.save(4, {self.one: {'me': 2}}).status_code, 204)
        self.assertFalse(_incomplete_onboarding_users(User.objects.filter(pk=self.user.pk)).exists())
        self.client.logout()
        self.assertIn(self.save(4, {self.one: {'me': 5}}).status_code, (401,403))

    def test_untapped_yes_no_options_save_as_1_without_becoming_required_or_reaching_the_feed(self):
        vegan, omnivore = self.question(mq.DIET, 'Vegan'), self.question(mq.DIET, 'Omnivore')
        picked, skipped = {'me': 5, 'span': [5, 5]}, {'me': 1, 'span': [1, 1]}
        self.assertEqual(self.save(mq.DIET, {vegan: picked, omnivore: skipped}).status_code, 204)
        required = lambda: set(UserRequiredQuestion.objects.filter(user=self.user).values_list('question_id', flat=True))
        answers = {a.question_id: a for a in UserAnswer.objects.filter(user=self.user)}
        self.assertEqual((answers[vegan.pk].me_answer, answers[vegan.pk].looking_for_answer), (5, 5))
        self.assertEqual((answers[omnivore.pk].me_answer, answers[omnivore.pk].looking_for_answer), (1, 1))
        # One exact value never hides anyone from Results.
        self.assertEqual([a.excluded_answer_values for a in answers.values()], [[], []])
        self.assertFalse(any(a.looking_for_open_to_all for a in answers.values()))
        self.assertEqual(required(), {vegan.pk})
        self.assertEqual(FeedActivity.objects.filter(user=self.user).count(), 1)
        self.assertEqual({q['name']: q['span'] for q in self.client.get(f'/api/question-editor/{mq.DIET}/').json()},
                         {'Vegan': [5, 5], 'Omnivore': [1, 1]})
        # Picking it later does count.
        self.assertEqual(self.save(mq.DIET, {omnivore: picked}).status_code, 204)
        self.assertEqual(required(), {vegan.pk, omnivore.pk})

    def test_wording_command_reports_first_and_writes_with_commit(self):
        politics = self.question(mq.POLITICS, 'Politics')
        call_command('update_mandatory_wording', stdout=StringIO())
        politics.refresh_from_db()
        self.assertEqual(politics.text, 'Politics')
        call_command('update_mandatory_wording', '--commit', stdout=StringIO())
        politics.refresh_from_db()
        self.assertEqual(politics.text, 'How politically engaged are you?')
        self.assertEqual(politics.answers.get(value='5').answer_text, 'Dedicated')
