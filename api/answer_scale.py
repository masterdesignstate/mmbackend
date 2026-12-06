"""Answer scales, and the Them range each answer is scored with.

A Them preference is a range (My Ideal Match min to max). The editor stores it on the
answer as excluded_answer_values (every scale value outside the range) plus a rounded
midpoint in looking_for_answer. Scoring and the admin calculation page read the range
back through them_range(), the same way the editor slider does (question_editor.answer_range).
"""
from collections import defaultdict

from django.core.cache import cache

from . import mandatory_questions as mq

DEFAULT_STOPS = [1, 2, 3, 4, 5]
STOPS_CACHE_KEY = 'question_scale_stops_v1'
STOPS_CACHE_SECONDS = 300


def stops_for(question_number, values):
    """The answer values a question's slider offers."""
    if question_number == mq.HAVE_KIDS:
        return [1, 5]
    if question_number == mq.FAITH:
        return list(DEFAULT_STOPS)
    return sorted({int(v) for v in values if v in ('1', '2', '3', '4', '5')}) or list(DEFAULT_STOPS)


def question_stops():
    """Scale stops for every question, keyed by question id. Cached briefly; scales rarely change."""
    stops = cache.get(STOPS_CACHE_KEY)
    if stops is None:
        from .models import Question, QuestionAnswer
        values = defaultdict(list)
        for question_id, value in QuestionAnswer.objects.values_list('question_id', 'value'):
            values[question_id].append(value)
        stops = {
            question_id: stops_for(number, values[question_id])
            for question_id, number in Question.objects.values_list('id', 'question_number')
        }
        cache.set(STOPS_CACHE_KEY, stops, STOPS_CACHE_SECONDS)
    return stops


def them_range(answer, stops):
    """(min, max) of the answer's Them preference. A single value comes back as (v, v);
    open to all keeps looking_for_answer 6, which the open-to-all rule handles."""
    point = answer.looking_for_answer
    excluded = answer.excluded_answer_values or []
    if answer.match_selected is False or not excluded:
        return point, point
    allowed = [value for value in stops if value not in excluded]
    return (min(allowed), max(allowed)) if allowed else (point, point)


def range_delta(low, high, me):
    """Distance from a Me answer to a Them range: 0 inside it, else to the nearest end."""
    if low <= me <= high:
        return 0
    if me > high:
        return me - high
    return low - me
