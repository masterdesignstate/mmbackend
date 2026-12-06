from types import SimpleNamespace

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from . import mandatory_questions as mq
from .answer_scale import range_delta, them_range
from .models import Question, QuestionAnswer, User, UserAnswer
from .question_editor import apply_range
from .services.compatibility_service import CompatibilityService

CONSTANTS = {'ADJUST_VALUE': 5.0, 'OTA': 0.5, 'EXPONENT': 2.0}


def answer(looking_for, excluded=(), match_selected=True):
    return SimpleNamespace(looking_for_answer=looking_for, excluded_answer_values=list(excluded),
                           match_selected=match_selected)


class RangeDeltaTests(SimpleTestCase):
    def test_delta_follows_the_three_steps(self):
        # Case 1 of the graphic: range 2-3, Me 5 is above the max.
        self.assertEqual(range_delta(2, 3, 5), 2)
        # Case 2 of the graphic: range 2-3, Me 1 is below the min.
        self.assertEqual(range_delta(2, 3, 1), 1)
        # Inside the range, including both ends.
        for me in (2, 3):
            self.assertEqual(range_delta(2, 3, me), 0)
        # A single value is a range of one, so it keeps the old |them - me|.
        self.assertEqual(range_delta(4, 4, 1), 3)

    def test_them_range_reads_the_editor_range(self):
        stops = [1, 2, 3, 4, 5]
        self.assertEqual(them_range(answer(3, excluded=[1, 2]), stops), (3, 5))
        self.assertEqual(them_range(answer(4, excluded=[1, 5]), stops), (2, 4))
        self.assertEqual(them_range(answer(2), stops), (2, 2))
        # No explicit match selection: score the stored single value, as before.
        self.assertEqual(them_range(answer(2, excluded=[5], match_selected=False), stops), (2, 2))
        # A two-value scale reads its own stops.
        self.assertEqual(them_range(answer(5, excluded=[1]), [1, 5]), (5, 5))

    def test_question_score_uses_ranges_in_both_directions(self):
        # Range 3-5 used to score as its midpoint 4, so a Me of 5 lost a point.
        m_a, max_a, m_b, max_b = CompatibilityService.calculate_question_score(
            my_them=4, my_importance=5, their_me=5,
            my_me=1, their_them=3, their_importance=5,
            constants=CONSTANTS, my_them_range=(3, 5), their_them_range=(2, 3),
        )
        self.assertEqual(m_a, max_a)
        factor = max_b / 5.0
        self.assertEqual(m_b, (5.0 - 1) * factor)


class RangeScoringIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Question.objects.update(is_mandatory=False)
        cls.question = Question.objects.create(
            question_number=mq.POLITICS, question_name='Politics', text='Politics', is_approved=True,
        )
        for value in range(1, 6):
            QuestionAnswer.objects.create(question=cls.question, value=str(value), answer_text=str(value), order=value)
        cls.me = User.objects.create_user('ranger', email='ranger@example.com', age=30)
        cls.them = User.objects.create_user('other', email='other@example.com', age=30)

    def setUp(self):
        cache.clear()

    def test_saved_range_scores_full_marks_anywhere_inside_it(self):
        mine = UserAnswer.objects.create(user=self.me, question=self.question, me_answer=3,
                                         looking_for_answer=3, looking_for_importance=5)
        UserAnswer.objects.create(user=self.them, question=self.question, me_answer=5,
                                  looking_for_answer=3, looking_for_importance=5)
        apply_range(self.me, self.question, mine, [3, 5])
        mine.refresh_from_db()
        self.assertEqual(mine.looking_for_answer, 4)  # the stored midpoint no longer drives the score

        scores = CompatibilityService.calculate_compatibility_between_users(self.me, self.them)
        self.assertEqual(scores['compatible_with_me'], 100.0)

        cache.clear()
        apply_range(self.me, self.question, mine, [1, 2])
        scores = CompatibilityService.calculate_compatibility_between_users(self.me, self.them)
        self.assertEqual(scores['compatible_with_me'], 40.0)  # Me 5 is 3 past the max of 2: (5 - 3) / 5
