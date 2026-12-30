"""Authenticated editor for complete answers and independently saved match preferences."""
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from . import mandatory_questions as mq
from .answer_scale import stops_for
from .models import MatchPreference, Question, User, UserAnswer, UserRequiredQuestion, FeedActivity
from .views import (UserAnswerViewSet, MIN_MATCHABLE_ANSWERS,
                    _allowed_excluded_answer_values_for_question, enqueue_user_for_recalculation,
                    process_user_compatibility_async)


def catalog():
    return Question.objects.filter(is_approved=True, is_disabled=False, question_number__isnull=False).prefetch_related('answers')


def choices(question):
    return stops_for(question.question_number, [v.value for v in question.answers.all()])


def answer_range(answer, stops):
    if not answer or answer.match_selected is False:
        return None
    allowed = [v for v in stops if v not in answer.excluded_answer_values]
    if answer.excluded_answer_values and allowed:
        return [min(allowed), max(allowed)]
    if answer.looking_for_open_to_all:
        return [stops[0], stops[-1]]
    return [answer.looking_for_answer] * 2


def apply_range(user, question, answer, span):
    stops = choices(question)
    prefs = MatchPreference.objects.filter(user=user, question=question)
    relationship = question.question_number == mq.RELATIONSHIP
    if span is None:
        prefs.delete()
        low, high = stops[0], stops[-1]
    else:
        if not isinstance(span, list) or len(span) != 2 or any(type(v) is not int or v not in stops for v in span):
            raise ValidationError('Choose two values on the question scale.')
        low, high = span
        if low > high:
            raise ValidationError('The minimum must be at or below the maximum.')
        if relationship and not answer:
            raise ValidationError('Answer this relationship option before setting its range.')
        if relationship and low != high and not low <= answer.me_answer <= high:
            raise ValidationError('The relationship range must include your own answer.')
        prefs.update_or_create(defaults={'minimum': low, 'maximum': high}, user=user, question=question)
    if answer:
        excluded = sorted(v for v in _allowed_excluded_answer_values_for_question(question)
                          if low != high and (v < low or v > high))
        answer.excluded_answer_values = excluded if span else []
        answer.match_selected = span is not None
        if not relationship:
            answer.looking_for_open_to_all = span is None or [low, high] == [stops[0], stops[-1]]
            answer.looking_for_answer = 6 if answer.looking_for_open_to_all else min(
                stops, key=lambda v: (abs(v - (low + high) / 2), -v))
        answer.save()


def schedule_refresh(user):
    def refresh():
        cache.delete('questions_metadata_v2')
        if user.questions_answered_count >= MIN_MATCHABLE_ANSWERS:
            enqueue_user_for_recalculation(user, force=True)
            process_user_compatibility_async(str(user.pk))
    transaction.on_commit(refresh, robust=True)


def apply_filter_ranges(user, edits):
    if not isinstance(edits, dict):
        raise ValidationError('Expected a list of question ranges keyed by question ID.')
    questions = {str(q.pk): q for q in catalog().filter(pk__in=edits)}
    if edits.keys() - questions.keys():
        raise ValidationError('One of these questions is no longer available.')
    answers = {str(a.question_id): a for a in UserAnswer.objects.filter(user=user, question_id__in=edits)}
    for key, span in edits.items():
        apply_range(user, questions[key], answers.get(key), span)
    if edits:
        schedule_refresh(user)


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def editor(request, number=None):
    if request.user.is_disabled or request.user.is_banned:
        return Response(status=403)
    questions = catalog()
    if number is not None:
        questions = questions.filter(question_number=number)
    if request.method == 'PUT' and number is None:
        return Response(status=405)
    with transaction.atomic():
        user = request.user if request.method == 'GET' else User.objects.select_for_update().get(pk=request.user.pk)
        rows = list(questions.order_by('question_number', 'group_number'))
        ids = [q.pk for q in rows]
        answers = {a.question_id: a for a in UserAnswer.objects.filter(user=user, question_id__in=ids)}
        prefs = {p.question_id: p for p in MatchPreference.objects.filter(user=user, question_id__in=ids)}
        if request.method == 'GET':
            required = set(UserRequiredQuestion.objects.filter(user=user, question_id__in=ids).values_list("question_id", flat=True))
            panel = set(user.ideal_match_questions) if isinstance(user.ideal_match_questions, list) else None
            result = []
            for q in rows:
                a, p = answers.get(q.pk), prefs.get(q.pk)
                if q.question_number == mq.ETHNICITY:
                    # Asian and Hawaiian stay available only for people who already
                    # answered them, so new chips do not reassign that ancestry.
                    legacy = q.question_name in {'Asian', 'Hawaiian'} or str(q.pk) == '14f4f27b-0e50-4b4a-8172-5d9e6a6eb39d'
                    if legacy and not (a or p):
                        continue
                stops = choices(q)
                name = q.question_name
                if q.question_number == mq.ETHNICITY:
                    name = {'Native': 'Native American', 'Hispanic': 'Latino'}.get(name, name)
                labels = {int(v.value): v.answer_text for v in q.answers.all() if v.value.isdigit()}
                span = [p.minimum, p.maximum] if p else answer_range(a, stops)
                result.append(dict(id=str(q.pk), number=q.question_number, name=name, text=q.text,
                                   group=q.group_name, stops=stops, labels=labels,
                                   skipMe=q.skip_me, skipMatch=q.skip_looking_for,
                                   me=a.me_answer if a else None, span=span,
                                   active=bool(p or (a and a.excluded_answer_values)),
                                   # Whether the saved answer leaves anyone out. A range dragged
                                   # to the full scale is kept but excludes nobody, so the Results
                                   # "My ideal match" section stops listing it.
                                   narrows=bool((p and [p.minimum, p.maximum] != [stops[0], stops[-1]])
                                                or (a and a.excluded_answer_values)),
                                   # In the Results "My ideal match" section: only the questions
                                   # the person put there. It starts empty for everyone.
                                   onPanel=panel is not None and str(q.pk) in panel,
                                   importance=a.looking_for_importance if a and number != mq.RELATIONSHIP else (a.me_importance if a else p.importance if p else 3),
                                   note=a.me_note if a else p.note if p else '', required=q.pk in required, shared=a.me_share if a else True))
            return Response(result)
        edits = request.data.get('edits')
        if not isinstance(edits, dict) or set(edits) - {str(q.pk) for q in rows}:
            raise ValidationError('Invalid questions for this editor.')
        for q in rows:
            data = edits.get(str(q.pk))
            if data is None:
                continue
            if not isinstance(data, dict):
                raise ValidationError('Invalid answer.')
            a = answers.get(q.pk)
            if 'me' in data:
                if data['me'] is None and a:
                    # Keep a match-only selection when its Me chip is removed.
                    if q.pk not in prefs and 'span' not in data and number != mq.RELATIONSHIP:
                        saved = answer_range(a, choices(q))
                        if saved:
                            MatchPreference.objects.create(user=user, question=q, minimum=saved[0], maximum=saved[1],
                                                           importance=a.looking_for_importance, note=a.me_note)
                    if number == mq.RELATIONSHIP:
                        MatchPreference.objects.filter(user=user, question=q).delete()
                    a.delete()
                    a = None
                elif data['me'] is not None:
                    if data['me'] not in choices(q):
                        raise ValidationError('Invalid Me value.')
                    previous = a.me_answer if a else None
                    if a is None:
                        a = UserAnswer(user=user, question=q, looking_for_answer=1 if number == mq.RELATIONSHIP else 6,
                                       looking_for_open_to_all=number != mq.RELATIONSHIP, match_selected=False)
                    a.me_answer = data['me']
                    a.me_open_to_all = False
                    created = a._state.adding
                    a.save()
                    # Yes/no pickers store every untapped option as 1. Those aren't something
                    # the person said about themselves, so they never become required or
                    # reach the feed; an option counts once it is picked.
                    picked = created
                    if number in mq.BINARY_QUESTION_NUMBERS:
                        picked = data['me'] != 1 and previous in (None, 1)
                    if picked and q.is_mandatory:
                        UserRequiredQuestion.objects.get_or_create(user=user, question=q)
                    if picked:
                        FeedActivity.objects.create(user=user, kind='question_answered', payload={
                            'question_id': str(q.pk), 'question_number': q.question_number, 'question_text': q.text})
                    if created and q.pk in prefs and 'span' not in data:
                        apply_range(user, q, a, [prefs[q.pk].minimum, prefs[q.pk].maximum])
            if 'required' in data:
                UserAnswerViewSet._sync_required_question(user, q, required_value=data['required'], required_present=True)
            if 'span' in data:
                apply_range(user, q, a, data['span'])
            pref = MatchPreference.objects.filter(user=user, question=q).first() if not a else None
            if 'importance' in data:
                value = data['importance']
                if type(value) is not int or value not in range(1, 6):
                    raise ValidationError('Invalid importance.')
                if a:
                    a.me_importance = value
                    if number != mq.RELATIONSHIP:
                        a.looking_for_importance = value
                if pref:
                    pref.importance = value
            if 'note' in data:
                note, err = UserAnswerViewSet._clean_me_note(data['note'])
                if err:
                    raise ValidationError(err.data)
                if a:
                    a.me_note = note
                    a.me_note_updated_at = timezone.now()
                if pref:
                    pref.note = note
            if pref:
                pref.save()
            if a:
                if 'shared' in data:
                    a.me_share = bool(data['shared'])
                a.save()
        if any(q.is_mandatory for q in rows) and not UserAnswer.objects.filter(user=user, question_id__in=ids).exists():
            raise ValidationError('Choose at least one answer for yourself.')
        UserAnswerViewSet._sync_answered_count(user)
        schedule_refresh(user)
    return Response(status=204)
