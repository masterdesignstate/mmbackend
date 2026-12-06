"""Property tests for the per-question scoring math.

The input space is small (answers 1-6, importance 1-5), so every property is checked
against every combination instead of a random sample. Each test states a rule that must
always hold; a failure prints the first input that breaks it.
"""
from itertools import product
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from . import mandatory_questions as mq
from .answer_scale import range_delta, them_range
from .models import Question, QuestionAnswer, User, UserAnswer
from .question_editor import apply_range, choices
from .services.compatibility_service import CompatibilityService

CONSTANTS = {'ADJUST_VALUE': 5.0, 'OTA': 0.5, 'EXPONENT': 2.0}
VALUES = range(1, 6)
SPANS = [(low, high) for low in VALUES for high in VALUES if low <= high]


def legacy_question_score(my_them, my_importance, their_me, my_me, their_them, their_importance,
                          my_open_to_all, their_open_to_all, constants):
    """The single-value formula before ranges, kept as the oracle for single values."""
    adjust, ota = constants['ADJUST_VALUE'], constants['OTA']
    mine = CompatibilityService.map_importance_to_factor(my_importance, constants['EXPONENT'])
    theirs = CompatibilityService.map_importance_to_factor(their_importance, constants['EXPONENT'])
    if (my_open_to_all or my_them == 6 or their_me == 6) and my_importance > 1:
        m_a, max_a = adjust * ota, adjust
    else:
        m_a, max_a = max(0.0, (adjust - abs(my_them - their_me)) * mine), adjust * mine
    if (their_open_to_all or their_them == 6 or my_me == 6) and their_importance > 1:
        m_b, max_b = adjust * ota, adjust
    else:
        m_b, max_b = max(0.0, (adjust - abs(my_me - their_them)) * theirs), adjust * theirs
    return m_a, max_a, m_b, max_b


class RangeDeltaProperties(SimpleTestCase):
    def test_delta_equals_distance_to_the_closest_value_in_the_range(self):
        # Equivalence with a naive oracle: try every value in the range, keep the nearest.
        for (low, high), me in product(SPANS, VALUES):
            with self.subTest(low=low, high=high, me=me):
                expected = min(abs(value - me) for value in range(low, high + 1))
                self.assertEqual(range_delta(low, high, me), expected)

    def test_delta_is_never_negative_and_zero_exactly_inside(self):
        for (low, high), me in product(SPANS, VALUES):
            with self.subTest(low=low, high=high, me=me):
                delta = range_delta(low, high, me)
                self.assertGreaterEqual(delta, 0)
                self.assertEqual(delta == 0, low <= me <= high)

    def test_widening_a_range_never_increases_the_delta(self):
        for (low, high), me in product(SPANS, VALUES):
            for wider_low, wider_high in SPANS:
                if wider_low <= low and wider_high >= high:
                    with self.subTest(range=(low, high), wider=(wider_low, wider_high), me=me):
                        self.assertLessEqual(range_delta(wider_low, wider_high, me), range_delta(low, high, me))


class QuestionScoreProperties(SimpleTestCase):
    def test_single_values_score_exactly_like_the_legacy_formula(self):
        answers, importances, flags = range(1, 7), range(1, 6), (False, True)
        for combo in product(answers, importances, answers, answers, answers, importances, flags, flags):
            my_them, my_imp, their_me, my_me, their_them, their_imp, my_ota, their_ota = combo
            kwargs = dict(my_them=my_them, my_importance=my_imp, their_me=their_me, my_me=my_me,
                          their_them=their_them, their_importance=their_imp,
                          my_open_to_all=my_ota, their_open_to_all=their_ota, constants=CONSTANTS)
            expected = legacy_question_score(**kwargs)
            self.assertEqual(CompatibilityService.calculate_question_score(**kwargs), expected, combo)
            self.assertEqual(CompatibilityService.calculate_question_score(
                **kwargs, my_them_range=(my_them, my_them), their_them_range=(their_them, their_them)),
                expected, combo)

    def test_scores_stay_between_zero_and_max(self):
        for (low, high), me, importance in product(SPANS, VALUES, range(1, 6)):
            m_a, max_a, m_b, max_b = CompatibilityService.calculate_question_score(
                my_them=low, my_importance=importance, their_me=me, my_me=me, their_them=low,
                their_importance=importance, constants=CONSTANTS,
                my_them_range=(low, high), their_them_range=(low, high))
            for score, ceiling in ((m_a, max_a), (m_b, max_b)):
                self.assertGreaterEqual(score, 0, (low, high, me, importance))
                self.assertLessEqual(score, ceiling, (low, high, me, importance))

    def test_a_range_never_scores_below_any_single_value_inside_it(self):
        for (low, high), point, me, importance in product(SPANS, VALUES, VALUES, range(1, 6)):
            if not low <= point <= high:
                continue
            ranged = CompatibilityService.calculate_question_score(
                my_them=point, my_importance=importance, their_me=me, my_me=1, their_them=1,
                their_importance=1, constants=CONSTANTS, my_them_range=(low, high))[0]
            single = CompatibilityService.calculate_question_score(
                my_them=point, my_importance=importance, their_me=me, my_me=1, their_them=1,
                their_importance=1, constants=CONSTANTS)[0]
            self.assertGreaterEqual(ranged, single, (low, high, point, me, importance))


class SavedRangeProperties(TestCase):
    """What the editor saves is what scoring reads back."""

    @classmethod
    def setUpTestData(cls):
        Question.objects.update(is_mandatory=False)
        cls.user = User.objects.create_user('props', email='props@example.com', age=30)
        cls.questions = []
        for number, values in ((mq.POLITICS, VALUES), (mq.HAVE_KIDS, (1, 5))):
            question = Question.objects.create(question_number=number, question_name=str(number),
                                               text=str(number), is_approved=True)
            for value in values:
                QuestionAnswer.objects.create(question=question, value=str(value), answer_text=str(value), order=value)
            cls.questions.append(question)

    def answer(self, question):
        UserAnswer.objects.filter(user=self.user, question=question).delete()
        return UserAnswer.objects.create(user=self.user, question=question, me_answer=choices(question)[0],
                                         looking_for_answer=choices(question)[0], looking_for_importance=3)

    def test_every_saved_range_reads_back_unchanged_and_saving_twice_changes_nothing(self):
        for question in self.questions:
            stops = choices(question)
            for low, high in [(a, b) for a in stops for b in stops if a <= b]:
                with self.subTest(question=question.question_number, span=(low, high)):
                    saved = self.answer(question)
                    apply_range(self.user, question, saved, [low, high])
                    saved.refresh_from_db()
                    if (low, high) == (stops[0], stops[-1]):
                        # The whole scale is open to all, which scoring handles by its own rule.
                        self.assertEqual(saved.looking_for_answer, 6)
                        self.assertTrue(saved.looking_for_open_to_all)
                    else:
                        self.assertEqual(them_range(saved, stops), (low, high))
                    fields = (saved.looking_for_answer, saved.excluded_answer_values, saved.looking_for_open_to_all)
                    apply_range(self.user, question, saved, [low, high])
                    saved.refresh_from_db()
                    self.assertEqual((saved.looking_for_answer, saved.excluded_answer_values,
                                      saved.looking_for_open_to_all), fields)

    def test_an_answer_without_a_saved_range_is_its_single_value(self):
        for value, excluded in product(range(1, 7), ([], [5])):
            answer = SimpleNamespace(looking_for_answer=value, excluded_answer_values=excluded, match_selected=False)
            self.assertEqual(them_range(answer, list(VALUES)), (value, value))
