from rest_framework import viewsets, permissions, status, filters
from rest_framework.exceptions import ValidationError
from rest_framework.decorators import action
from rest_framework.response import Response
from django.db import transaction
from django.core import signing
from django.db.models import Q, F, Count, Exists, OuterRef, Prefetch
from django.utils import timezone
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from datetime import timedelta
from uuid import UUID
import json
import logging
import time
from collections import defaultdict

logger = logging.getLogger(__name__)

from .models import (
    User, MatchPreference, UserRestrictionHistory, Tag, Question, UserAnswer, UserRequiredQuestion, Compatibility,
    UserResult, Message, PictureModeration, UserReport, UserOnlineStatus, UserTag, Controls,
    Notification, Conversation, UserPicture,
    Post, PostImage, PostHashtag, PostRevision, PostReaction, PostComment, FeedActivity,
    PromptTemplate, UserProfilePrompt, PromptPollVote, RestrictedWord, SavedResultFilter,
)
from .services.compatibility_service import CompatibilityService
from .services import active_limits as active_limits_service
from .services.dummy_activity import (
    DUMMY_EMAIL_DOMAIN,
    all_dummy_users_queryset,
    create_user_result_with_notifications,
    simulate_dummy_reciprocation,
)
from .services.email_verification import apply_email_verification_restriction, send_verification_email
from .analytics import capture as posthog_capture
from .services.compatibility_queue import (
    enqueue_user_for_recalculation,
    process_user_compatibility_async,
    should_enqueue_after_answer,
    MIN_MATCHABLE_ANSWERS,
)
from .serializers import (
    UserSerializer, TagSerializer, QuestionSerializer, UserAnswerSerializer,
    UserRequiredQuestionSerializer, CompatibilitySerializer, UserResultSerializer, MessageSerializer,
    PictureModerationSerializer, UserReportSerializer, UserOnlineStatusSerializer,
    DetailedUserSerializer, DetailedQuestionSerializer, UserTagSerializer,
    SimpleUserSerializer, ControlsSerializer, NotificationSerializer, ConversationSerializer,
    PromptTemplateSerializer, UserProfilePromptSerializer, PromptPollVoteSerializer,
    RestrictedWordSerializer, SavedResultFilterSerializer,
)
from .result_filters import (
    active_compatibility_ranges, clean_compatibility_ranges, clean_results_filters,
    saved_compatibility_ranges,
)
from .permissions import IsDashboardAdmin
from . import mandatory_questions as mq
from .utils.admin_utils import profile_answer_key
from .utils.word_filter import clear_restricted_words_cache


DEFAULT_EXCLUDED_ANSWER_VALUES = {1, 2, 3, 4, 5}
DEFAULT_IMPORTANCE_EXCLUSION_VALUES = {1, 2, 3, 4, 5}


def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'on'}
    return bool(value)


def _allowed_answer_values_for_question(question):
    if not question:
        return DEFAULT_EXCLUDED_ANSWER_VALUES

    if question.question_number == mq.FAITH:
        return DEFAULT_EXCLUDED_ANSWER_VALUES

    answer_values = set()
    for raw_value in question.answers.values_list('value', flat=True):
        try:
            answer_value = int(raw_value)
        except (TypeError, ValueError):
            continue
        if 1 <= answer_value <= 5:
            answer_values.add(answer_value)

    return answer_values or DEFAULT_EXCLUDED_ANSWER_VALUES


def _normalize_question_answer_value(value, question, open_to_all=False):
    if _coerce_bool(open_to_all):
        return 6

    try:
        answer_value = int(value)
    except (TypeError, ValueError):
        raise ValueError('answer values must be integers from 1 to 5')

    allowed_values = _allowed_answer_values_for_question(question)
    if answer_value not in allowed_values:
        allowed_display = ', '.join(str(item) for item in sorted(allowed_values))
        raise ValueError(f'answer values for this question can only be: {allowed_display}')

    return answer_value


def _allowed_excluded_answer_values_for_question(question):
    if not question:
        return DEFAULT_EXCLUDED_ANSWER_VALUES

    question_number = question.question_number

    # Exclusions are scale-based for these questions even when the answer UI is grouped.
    if question_number in mq.FULL_SCALE_EXCLUSION_NUMBERS:
        return DEFAULT_EXCLUDED_ANSWER_VALUES

    if question_number == mq.EDUCATION:
        return set(mq.EDUCATION_EXCLUSION_VALUES)

    if question_number == mq.HAVE_KIDS:
        return set(mq.HAVE_KIDS_EXCLUSION_VALUES)

    return _allowed_answer_values_for_question(question)


def _normalize_excluded_answer_values(value, question=None, drop_unsupported=False, own_answer=None):
    if value in (None, ''):
        return []
    if not isinstance(value, list):
        raise ValueError('excluded_answer_values must be a list')

    allowed_values = _allowed_excluded_answer_values_for_question(question)
    try:
        own_answer_value = int(own_answer) if own_answer is not None else None
    except (TypeError, ValueError):
        own_answer_value = None
    normalized = []
    for raw_value in value:
        try:
            answer_value = int(raw_value)
        except (TypeError, ValueError):
            raise ValueError('excluded_answer_values must contain integers from 1 to 5')
        if answer_value < 1 or answer_value > 5:
            raise ValueError('excluded_answer_values must contain integers from 1 to 5')
        if answer_value not in allowed_values:
            if drop_unsupported:
                continue
            allowed_display = ', '.join(str(item) for item in sorted(allowed_values)) or 'none'
            raise ValueError(
                f'excluded_answer_values for this question can only contain: {allowed_display}'
            )
        if own_answer_value == answer_value:
            continue
        if answer_value not in normalized:
            normalized.append(answer_value)
    return normalized


def _normalize_importance_exclusion_values(value, drop_unsupported=False):
    if value in (None, ''):
        return []
    if not isinstance(value, list):
        raise ValueError('importance_exclusion_values must be a list')

    normalized = []
    for raw_value in value:
        try:
            importance_value = int(raw_value)
        except (TypeError, ValueError):
            raise ValueError('importance_exclusion_values must contain integers from 1 to 5')
        if importance_value not in DEFAULT_IMPORTANCE_EXCLUSION_VALUES:
            if drop_unsupported:
                continue
            raise ValueError('importance_exclusion_values must contain integers from 1 to 5')
        if importance_value not in normalized:
            normalized.append(importance_value)
    return normalized


def _exclusion_blocked_value(question, me_answer, me_open_to_all, looking_for_answer, looking_for_open_to_all):
    """The value a viewer cannot exclude: their Them answer.

    Relationship has no Them side, so that question blocks the Me answer instead.
    Open to all means they did not pick a value, so nothing is blocked.
    """
    if getattr(question, 'question_number', None) == mq.RELATIONSHIP:
        return None if me_open_to_all else me_answer
    return None if looking_for_open_to_all else looking_for_answer


def _exclusion_blocked_for_answer(answer):
    return _exclusion_blocked_value(
        answer.question,
        answer.me_answer,
        answer.me_open_to_all,
        answer.looking_for_answer,
        answer.looking_for_open_to_all,
    )


def _answer_excluded_user_ids(current_user, candidates=None):
    excluded_by_question = {}
    current_answers = UserAnswer.objects.filter(
        user=current_user, question__is_disabled=False,
    ).select_related('question').only(
        'question_id',
        'excluded_answer_values',
        'me_answer',
        'me_open_to_all',
        'looking_for_answer',
        'looking_for_open_to_all',
        'question__question_number',
        'question__question_name',
        'question__group_number',
    )

    for answer in current_answers:
        excluded_values = _normalize_excluded_answer_values(
            answer.excluded_answer_values,
            question=answer.question,
            drop_unsupported=True,
            own_answer=_exclusion_blocked_for_answer(answer),
        )
        if excluded_values:
            excluded_by_question[answer.question_id] = excluded_values

    if not excluded_by_question:
        return set()

    candidate_answer_filter = Q()
    for question_id, excluded_values in excluded_by_question.items():
        candidate_answer_filter |= Q(question_id=question_id, me_answer__in=excluded_values)
    answers = UserAnswer.objects.filter(candidate_answer_filter).exclude(user=current_user)
    if candidates is not None:
        answers = answers.filter(user_id__in=candidates)
    return set(answers.values_list('user_id', flat=True))


def _apply_answer_exclusions(compatibilities, current_user):
    return _exclude_users_from_results(
        compatibilities, current_user, _answer_excluded_user_ids(current_user),
    )


def _importance_excluded_user_ids(current_user, candidates=None):
    excluded_importance_values = _normalize_importance_exclusion_values(
        getattr(current_user, 'importance_exclusion_values', []),
        drop_unsupported=True,
    )
    if not excluded_importance_values:
        return set()

    critical_question_ids = UserAnswer.objects.filter(
        user=current_user,
        looking_for_importance=5,
        question__is_disabled=False,
    ).values('question_id')
    answers = UserAnswer.objects.filter(
        question_id__in=critical_question_ids,
        looking_for_importance__in=excluded_importance_values,
    ).exclude(user=current_user)
    if candidates is not None:
        answers = answers.filter(user_id__in=candidates)
    return set(answers.values_list('user_id', flat=True))


def _apply_importance_exclusions(compatibilities, current_user):
    return _exclude_users_from_results(
        compatibilities, current_user, _importance_excluded_user_ids(current_user),
    )


def _saved_filter_range(filters, key, default_min, default_max):
    """A saved Results range. A missing filter is the default, which hides nobody inside it."""
    if not isinstance(filters, dict):
        return default_min, default_max
    raw = filters.get(key)
    if not isinstance(raw, dict):
        return default_min, default_max
    try:
        return int(raw.get('min', default_min)), int(raw.get('max', default_max))
    except (TypeError, ValueError):
        return default_min, default_max


def _score_from_others_perspective(comp, other_is_user1, compatibility_type):
    """The compatibility number the other person filtered on."""
    if compatibility_type == 'compatible_with_me':
        value = comp.compatible_with_me if other_is_user1 else comp.im_compatible_with
    elif compatibility_type == 'im_compatible_with':
        value = comp.im_compatible_with if other_is_user1 else comp.compatible_with_me
    else:
        value = comp.overall_compatibility
    if value is None:
        return None
    return float(value)


def _outside(value, bounds):
    low, high = bounds
    return value < low or value > high


def _pair_filter_excludes(owner, other, comp, miles, filters, *, reverse=False):
    min_age, max_age = _saved_filter_range(filters, 'age', 18, 80)
    if reverse:
        if (min_age, max_age) != (18, 80) and other.age is not None and _outside(other.age, (min_age, max_age)):
            return True
    elif (min_age, max_age) != (18, 80):
        if other.age is None or (min_age != 18 and other.age < min_age) or (max_age != 80 and other.age > max_age):
            return True

    distance = _saved_filter_range(filters, 'distance', 1, 100)
    if miles is not None and distance != (1, 100) and _outside(miles, distance):
        return True

    if comp is None:
        return False
    try:
        ranges = active_compatibility_ranges(saved_compatibility_ranges(filters))
    except ValueError:
        return False
    if not ranges:
        return False

    required_tags = set(filters.get('tags', [])) & {'Required', 'Pending', 'Their Required', 'Their Pending'}
    if not reverse and (filters.get('requiredOnly') or required_tags):
        scope = 'their' if filters.get('requiredScope') == 'their' or required_tags & {'Their Required', 'Their Pending'} else 'my'
        result = _profile_required_scores(owner, other, comp, scope)
        return any(_outside(_matching_required_score(result, kind, scope), bounds) for kind, bounds in ranges.items())

    for kind, bounds in ranges.items():
        score = _score_from_others_perspective(comp, comp.user1_id == owner.id, kind)
        if (score is None and not reverse) or (score is not None and _outside(score, bounds)):
            return True
    return False


def _match_only_ranges():
    # Completed answers already participate through their stored exclusion values.
    completed = UserAnswer.objects.filter(user_id=OuterRef('user_id'), question_id=OuterRef('question_id'))
    return MatchPreference.objects.filter(~Exists(completed), question__is_disabled=False).exclude(minimum=F('maximum'))


def _incoming_answer_exclusions(viewer, candidates):
    hidden = set()
    viewer_answers = dict(UserAnswer.objects.filter(
        user=viewer, question__is_disabled=False, me_answer__isnull=False,
    ).values_list('question_id', 'me_answer'))
    if viewer_answers:
        rows = UserAnswer.objects.filter(
            question_id__in=viewer_answers, question__is_disabled=False,
        ).exclude(user=viewer).exclude(excluded_answer_values=[]).select_related('question')
        if candidates is not None:
            rows = rows.filter(user_id__in=candidates)
        for answer in rows:
            excluded = _normalize_excluded_answer_values(
                answer.excluded_answer_values, question=answer.question,
                drop_unsupported=True, own_answer=_exclusion_blocked_for_answer(answer),
            )
            if viewer_answers[answer.question_id] in excluded:
                hidden.add(answer.user_id)
    prefs = _match_only_ranges().filter(question_id__in=viewer_answers, question__is_disabled=False)
    if candidates is not None:
        prefs = prefs.filter(user_id__in=candidates)
    for pref in prefs.exclude(minimum=F('maximum')):
        value = viewer_answers[pref.question_id]
        if value <= 5 and not pref.minimum <= value <= pref.maximum:
            hidden.add(pref.user_id)
    importance = dict(UserAnswer.objects.filter(user=viewer, question__is_disabled=False)
                      .values_list('question_id', 'looking_for_importance'))
    critical = UserAnswer.objects.filter(question_id__in=importance, looking_for_importance=5)
    if candidates is not None:
        critical = critical.filter(user_id__in=candidates)
    for owner, question, excluded in critical.exclude(user__importance_exclusion_values=[]).values_list(
            'user_id', 'question_id', 'user__importance_exclusion_values'):
        if importance[question] in excluded:
            hidden.add(owner)
    return hidden


def _match_excluded_user_ids(viewer, min_distance=None, max_distance=None, *, target=None, incoming_only=False):
    """Match exclusions shared by Results and the per-profile access check."""
    from .city_distances import distance_between

    candidates = [target.id] if target else None
    hidden = set()
    if not incoming_only:
        hidden.update(_answer_excluded_user_ids(viewer, candidates))
        hidden.update(_importance_excluded_user_ids(viewer, candidates))
        outside_range = Q()
        for pref in _match_only_ranges().filter(user=viewer):
            if (pref.minimum, pref.maximum) == (1, 5):
                continue
            outside_range |= Q(question_id=pref.question_id) & ~Q(me_answer__range=(pref.minimum, pref.maximum))
        if outside_range:
            outside = UserAnswer.objects.filter(outside_range, me_answer__lte=5)
            if target:
                outside = outside.filter(user=target)
            hidden.update(outside.values_list('user_id', flat=True))

    if target:
        pairs = Compatibility.objects.filter(
            Q(user1=viewer, user2=target) | Q(user1=target, user2=viewer)
        )
        pair_users = [(pairs.first(), target)]
    else:
        pairs = Compatibility.objects.filter(
            Q(user1=viewer) | Q(user2=viewer)
        ).select_related('user1', 'user2')
        pair_users = (
            (comp, comp.user2 if comp.user1_id == viewer.id else comp.user1) for comp in pairs
        )

    for comp, other in pair_users:
        miles = distance_between(viewer.live, other.live)
        if _pair_filter_excludes(other, viewer, comp, miles, other.results_filters or {}, reverse=True):
            hidden.add(other.id)
        if not incoming_only and target and _pair_filter_excludes(viewer, other, comp, miles, viewer.results_filters or {}):
            hidden.add(other.id)
        if miles is not None and (min_distance is not None or max_distance is not None):
            if _outside(miles, (1 if min_distance is None else min_distance, 100 if max_distance is None else max_distance)):
                hidden.add(other.id)

    hidden.update(_incoming_answer_exclusions(viewer, candidates))
    return hidden


SEARCH_GRANT_SALT = 'results-excluded-profile'
SEARCH_GRANT_MAX_AGE = 300


def _search_grant(viewer, target):
    return signing.dumps([str(viewer.id), str(target.id)], salt=SEARCH_GRANT_SALT)


def _valid_search_grant(token, viewer, target):
    if not token:
        return False
    try:
        pair = signing.loads(token, salt=SEARCH_GRANT_SALT, max_age=SEARCH_GRANT_MAX_AGE)
    except signing.BadSignature:
        return False
    return pair == [str(viewer.id), str(target.id)]


def _required_compatibility_scores(comp, viewer):
    is_user1 = comp.user1_id == viewer.id
    return {
        'required_overall_compatibility': comp.required_overall_compatibility,
        'required_compatible_with_me': comp.required_compatible_with_me if is_user1 else comp.required_im_compatible_with,
        'required_im_compatible_with': comp.required_im_compatible_with if is_user1 else comp.required_compatible_with_me,
        'their_required_compatibility': comp.their_required_compatibility if is_user1 else comp.required_compatible_with_me,
        'required_mutual_questions_count': comp.required_mutual_questions_count,
    }


def _refresh_their_required_score(result, viewer, other):
    if not result['compatibility'].get('their_required_compatibility'):
        scores = CompatibilityService.calculate_compatibility_between_users(viewer, other)
        result['compatibility']['their_required_compatibility'] = scores.get('their_required_compatibility', 0)


def _profile_required_scores(viewer, other, comp, scope):
    required = defaultdict(set)
    for user_id, question_id in UserRequiredQuestion.objects.filter(
        user__in=[viewer, other], question__is_disabled=False,
    ).values_list('user_id', 'question_id'):
        required[user_id].add(question_id)
    answers = defaultdict(list)
    for answer in UserAnswer.objects.filter(user__in=[viewer, other]):
        answers[answer.user_id].append(answer)
    missing_required = not required[viewer.id].issubset({answer.question_id for answer in answers[other.id]})
    their_missing_required = not required[other.id] or not required[other.id].issubset(
        {answer.question_id for answer in answers[viewer.id]}
    )
    result = {
        'compatibility': _required_compatibility_scores(comp, viewer),
        'missing_required': missing_required,
        'their_missing_required': their_missing_required,
    }
    if missing_required or (their_missing_required and required[other.id]):
        result['compatibility_non_required'] = CompatibilityService.calculate_compatibility_between_users(
            viewer, other, exclude_required=True,
            user1_answers=[answer for answer in answers[viewer.id] if answer.question_id not in required[viewer.id]],
            user2_answers=[answer for answer in answers[other.id] if answer.question_id not in required[viewer.id]],
            user1_required_qids=required[viewer.id], user2_required_qids=required[other.id],
        )
    if scope == 'their':
        _refresh_their_required_score(result, viewer, other)
    return result


def _matching_required_score(result, kind, scope):
    compatibility = result['compatibility']
    if scope == 'their' and kind == 'im_compatible_with':
        return float(compatibility.get('their_required_compatibility') or 0)
    key = 'overall_compatibility' if kind == 'overall' else kind
    if result.get('missing_required') or result.get('their_missing_required'):
        non_required = result.get('compatibility_non_required')
        if non_required:
            return float(non_required.get(key) or 0)
    return float(compatibility.get(f'required_{key}') or 0)


def _exclude_users_from_results(compatibilities, viewer, user_ids):
    """Drop these people from a viewer's Results.

    The ids are a concrete list on purpose. A subquery inside exclude(Q | Q) can be
    planned so the page LIMIT runs before those people drop out, which leaves a short
    page and an empty slot.
    """
    user_ids = list(user_ids)
    if not user_ids:
        return compatibilities
    return compatibilities.exclude(
        Q(user1=viewer, user2_id__in=user_ids) |
        Q(user2=viewer, user1_id__in=user_ids)
    )


def _incomplete_onboarding_users(users):
    from django.db.models import Case, When, Value, IntegerField
    numbers = Question.objects.filter(is_mandatory=True, is_approved=True, is_disabled=False).values_list('question_number', flat=True)
    mandatory_count = len(mq.checklist_numbers(numbers))
    if not mandatory_count:
        return users.none()
    return users.annotate(
        mandatory_answered=Count(
            Case(When(answers__question__question_number=mq.MALE, then=Value(mq.FEMALE)),
                 default=F('answers__question__question_number'), output_field=IntegerField()),
            filter=Q(answers__question__is_mandatory=True, answers__question__is_approved=True, answers__question__is_disabled=False),
            distinct=True,
        )
    ).filter(mandatory_answered__lt=mandatory_count)


def _exclude_incomplete_onboarding(compatibilities, viewer):
    return _exclude_users_from_results(
        compatibilities, viewer, _incomplete_onboarding_users(User.objects.all()).values_list('id', flat=True),
    )


def _people_search(viewer, term, field, params):
    from .city_distances import distance_between
    predicate = (Q(first_name__icontains=term) | Q(last_name__icontains=term)
                 if field == 'name' else Q(**{f'{field}__icontains': term}))
    users = User.objects.filter(predicate, is_disabled=False, is_banned=False).exclude(pk=viewer.pk)
    # Hiding works both ways in search: someone who hid the viewer never shows, and someone
    # the viewer hid shows only when the viewer filters by the Hidden tag (and then only them).
    users = users.exclude(pk__in=UserResult.objects.filter(result_user=viewer, tag='hide').values('user_id'))
    viewer_hid = UserResult.objects.filter(user=viewer, tag='hide').values('result_user_id')
    if any(tag.lower() in ('hidden', 'hide') for tag in params.getlist('tags')):
        users = users.filter(pk__in=viewer_hid)
    else:
        users = users.exclude(pk__in=viewer_hid)
    users = users.exclude(pk__in=_incomplete_onboarding_users(users).values('pk'))
    incoming = _incoming_answer_exclusions(viewer, users.values('pk'))
    candidates = users.exclude(pk__in=incoming, allow_excluded_search=False).order_by('username', 'id')
    pairs = {c.user2_id if c.user1_id == viewer.id else c.user1_id: c for c in Compatibility.objects.filter(
        Q(user1=viewer, user2__in=candidates) | Q(user2=viewer, user1__in=candidates))}
    visible = []
    for user in candidates:
        comp = pairs.get(user.pk)
        if not user.allow_excluded_search and _pair_filter_excludes(
                user, viewer, comp, distance_between(viewer.live, user.live), user.results_filters or {}, reverse=True):
            continue
        visible.append(user)
    try:
        page = max(1, int(params.get('page', 1)))
        size = min(1000, max(1, int(params.get('page_size', 15))))
    except (TypeError, ValueError):
        return Response({'error': 'Invalid page or page size.'}, status=400)
    items = []
    for user in visible[(page - 1) * size:page * size]:
        comp = pairs.get(user.pk)
        scores = {key: _score_from_others_perspective(comp, comp.user1_id == viewer.id, key) if comp else None
                  for key in ('overall_compatibility', 'compatible_with_me', 'im_compatible_with')}
        scores['mutual_questions_count'] = comp.mutual_questions_count if comp else 0
        if comp:
            scores.update(_required_compatibility_scores(comp, viewer))
        items.append({'user': SimpleUserSerializer(user).data, 'compatibility': scores,
                      'profile_search_grant': _search_grant(viewer, user)})
    return Response({'results': items, 'count': len(items), 'total_count': len(visible),
                     'page': page, 'page_size': size, 'has_next': page * size < len(visible)})


def _restriction_expires_at(restriction_type, restriction_date, restriction_duration):
    if restriction_type != 'temporary' or not restriction_date or restriction_duration is None:
        return None
    try:
        duration_days = int(restriction_duration)
    except (TypeError, ValueError):
        return None
    return restriction_date + timedelta(days=duration_days)


def _create_restriction_history(user, restricted_at=None):
    restriction_type = user.restriction_type or (
        'permanent' if user.restriction_duration == 0 else 'temporary'
    )
    restricted_at = restricted_at or user.restriction_date or user.ban_date or timezone.now()
    expires_at = _restriction_expires_at(
        restriction_type,
        restricted_at,
        user.restriction_duration,
    )
    return UserRestrictionHistory.objects.create(
        user=user,
        restriction_type=restriction_type,
        duration_days=user.restriction_duration,
        reason=user.restriction_reason or user.ban_reason or 'admin_restriction',
        reason_detail=user.restriction_reason_detail or '',
        restricted_at=restricted_at,
        expires_at=expires_at,
    )


def _close_active_restriction_history(user, end_reason, ended_at=None, moderator_notes=''):
    history = UserRestrictionHistory.objects.filter(
        user=user,
        ended_at__isnull=True,
    ).order_by('-restricted_at').first()

    if not history and user.restriction_type and user.restriction_date:
        history = _create_restriction_history(user)

    if not history:
        return None

    history.ended_at = ended_at or timezone.now()
    history.end_reason = end_reason
    if moderator_notes:
        history.moderator_notes = moderator_notes
    history.save(update_fields=['ended_at', 'end_reason', 'moderator_notes'])
    return history


def _close_orphan_active_restriction_history(user):
    history = UserRestrictionHistory.objects.filter(
        user=user,
        ended_at__isnull=True,
    ).order_by('-restricted_at').first()

    if not history or user.is_banned:
        return None

    now = timezone.now()
    if history.restriction_type == 'temporary' and history.expires_at and history.expires_at <= now:
        history.ended_at = history.expires_at
        history.end_reason = 'expired'
    else:
        history.ended_at = now
        history.end_reason = 'removed'
    history.save(update_fields=['ended_at', 'end_reason'])
    return history


def _clear_user_restriction(user):
    user.is_banned = False
    user.restriction_type = None
    user.restriction_duration = None
    user.restriction_reason = ''
    user.restriction_reason_detail = ''
    user.restriction_date = None
    user.save(update_fields=[
        'is_banned', 'restriction_type', 'restriction_duration',
        'restriction_reason', 'restriction_reason_detail', 'restriction_date',
    ])


def _expire_temporary_restriction(user):
    if not user.is_banned:
        _close_orphan_active_restriction_history(user)
        return False

    if not UserRestrictionHistory.objects.filter(user=user, ended_at__isnull=True).exists():
        _create_restriction_history(user)

    expires_at = _restriction_expires_at(
        user.restriction_type,
        user.restriction_date,
        user.restriction_duration,
    )
    if not expires_at or timezone.now() < expires_at:
        return False

    _close_active_restriction_history(user, 'expired', ended_at=expires_at)
    _clear_user_restriction(user)
    return True


def _expire_temporary_restrictions(queryset=None):
    if queryset is None:
        queryset = User.objects.all()

    candidate_ids = set(queryset.filter(is_banned=True).values_list('id', flat=True))
    candidate_ids.update(
        UserRestrictionHistory.objects.filter(
            user_id__in=queryset.values('id'),
            ended_at__isnull=True,
        ).values_list('user_id', flat=True)
    )

    candidate_users = User.objects.filter(
        id__in=candidate_ids,
    ).only(
        'id', 'username', 'is_banned', 'restriction_type', 'restriction_duration',
        'restriction_reason', 'restriction_reason_detail', 'restriction_date',
        'ban_date', 'ban_reason',
    )
    for user in candidate_users:
        _expire_temporary_restriction(user)


def _apply_user_restriction(user, restriction_type, duration, reason, reason_detail=''):
    _expire_temporary_restriction(user)
    now = timezone.now()

    if user.is_banned or UserRestrictionHistory.objects.filter(user=user, ended_at__isnull=True).exists():
        _close_active_restriction_history(user, 'replaced', ended_at=now)

    if restriction_type == 'permanent':
        duration_days = 0
    else:
        restriction_type = 'temporary'
        try:
            duration_days = max(1, int(duration))
        except (TypeError, ValueError):
            duration_days = 30

    user.is_banned = True
    user.restriction_type = restriction_type
    user.restriction_duration = duration_days
    user.restriction_reason = reason or 'admin_restriction'
    user.restriction_reason_detail = reason_detail or ''
    user.restriction_date = now
    user.save(update_fields=[
        'is_banned', 'restriction_type', 'restriction_duration',
        'restriction_reason', 'restriction_reason_detail', 'restriction_date',
    ])
    _create_restriction_history(user, restricted_at=now)


def _remove_user_restriction(user, description=''):
    if _expire_temporary_restriction(user):
        return

    if user.is_banned or UserRestrictionHistory.objects.filter(user=user, ended_at__isnull=True).exists():
        _close_active_restriction_history(user, 'removed', moderator_notes=description or '')

    _clear_user_restriction(user)


def _resolve_acting_admin(request):
    """Resolve the admin performing a privileged dashboard action, or None.

    The dashboard never establishes a Django session, so it identifies itself with an
    explicit user_id (query param or body) — the same convention
    PictureModerationViewSet._get_admin_user already uses. Accepts either the custom
    is_admin flag or Django's is_staff, since some real accounts carry only one.
    Fails closed: any missing/unknown/non-admin id returns None.
    """
    if request.user.is_authenticated and (
        getattr(request.user, 'is_admin', False) or request.user.is_staff
    ):
        return request.user

    user_id = request.query_params.get('user_id') if hasattr(request, 'query_params') else None
    if not user_id:
        try:
            user_id = (request.data or {}).get('user_id')
        except Exception:
            user_id = None
    if not user_id:
        return None

    try:
        user = User.objects.get(id=user_id)
    except Exception:
        return None

    return user if (user.is_admin or user.is_staff) else None


class UserViewSet(viewsets.ModelViewSet):
    serializer_class = UserSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['username', 'first_name', 'last_name', 'from_location', 'live', 'bio']
    ordering_fields = ['age', 'height', 'questions_answered_count', 'last_active']
    ordering = ['-last_active']

    def get_queryset(self):
        _expire_temporary_restrictions()

        # The is_banned filter below exists to keep restricted people out of DISCOVERY.
        # It must not apply to detail actions that operate on a single, known user:
        #
        #  - retrieve            so the frontend can detect the ban and show its overlay
        #  - restrict / remove_restriction / destroy / set_approval
        #        admin actions that may target a banned user (or the admin themself)
        #  - pictures / reorder_pictures / delete_picture / update_online_status
        #        these are self-service. A brand new signup is is_banned=True until they
        #        verify their email (see apply_email_verification_restriction), so
        #        filtering here made someone invisible to their own endpoints during
        #        onboarding — uploading a photo 404'd with "No User matches the given
        #        query" at exactly the moment they were asked to upload one.
        if self.action in [
            'retrieve', 'restrict', 'remove_restriction', 'destroy', 'set_approval',
            'pictures', 'reorder_pictures', 'delete_picture', 'update_online_status',
        ]:
            return User.objects.prefetch_related(Prefetch(
                'answers',
                queryset=UserAnswer.objects.filter(question__is_disabled=False).select_related('question'),
            )).all()

        # For list/other actions, exclude banned users and current user
        queryset = User.objects.filter(
            is_banned=False, is_disabled=False,
        ).exclude(id=self.request.user.id)

        logger.info(f"UserViewSet.get_queryset() called. Request: {self.request.method} {self.request.path}")
        logger.info(f"Query params: {self.request.query_params}")
        logger.info(f"Returning {queryset.count()} users")

        return queryset

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return DetailedUserSerializer
        return UserSerializer

    def get_serializer_context(self):
        """DetailedUserSerializer nests UserAnswerSerializer, so notes need a visibility resolver here too."""
        context = super().get_serializer_context()
        viewer, _ = _resolve_viewer(self.request)
        context['note_visible_author_ids'] = NoteVisibilityResolver(viewer)
        return context

    def retrieve(self, request, *args, **kwargs):
        """Auto-unban users whose temporary restriction has expired"""
        instance = self.get_object()
        _expire_temporary_restriction(instance)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=False, methods=['get', 'put'])
    def excluded_search_preference(self, request):
        viewer = request.user
        if not viewer.is_authenticated or viewer.is_disabled or viewer.is_banned:
            return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
        if request.method == 'PUT':
            enabled = request.data.get('allow_excluded_search')
            if not isinstance(enabled, bool):
                return Response({'error': 'Expected a boolean'}, status=status.HTTP_400_BAD_REQUEST)
            User.objects.filter(pk=viewer.pk).update(allow_excluded_search=enabled)
            viewer.allow_excluded_search = enabled
        response = Response({
            'allow_excluded_search': viewer.allow_excluded_search,
        })
        response['Cache-Control'] = 'private, no-store'
        return response

    @action(detail=True, methods=['get'])
    def profile_access(self, request, pk=None):
        viewer = request.user
        if not viewer.is_authenticated or viewer.is_disabled or viewer.is_banned:
            return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            target = User.objects.filter(pk=pk).first()
        except DjangoValidationError:
            target = None
        if not target:
            return Response({'error': 'Profile not found'}, status=status.HTTP_404_NOT_FOUND)
        _expire_temporary_restriction(target)
        # Why the viewer cannot open this profile, so the gate can say so: 'inactive' (the
        # account is off or unfinished), 'no_match' (either side's match preferences
        # exclude the pair) or 'hidden' (they hid the viewer). Someone the viewer hid can still
        # be opened: they reach them through the Hidden tag. None means available.
        reason = None
        if target.is_disabled or target.is_banned:
            reason = 'inactive'
        elif target.id != viewer.id and not (viewer.is_admin or viewer.is_staff):
            from_search = _valid_search_grant(request.headers.get('X-Results-Search-Grant'), viewer, target)
            excluded = target.id in _match_excluded_user_ids(viewer, target=target, incoming_only=from_search)
            if excluded and not (from_search and target.allow_excluded_search):
                reason = 'no_match'
            elif from_search and UserResult.objects.filter(user=target, result_user=viewer, tag='hide').exists():
                reason = 'hidden'
            elif from_search and _incomplete_onboarding_users(User.objects.filter(pk=target.pk)).exists():
                reason = 'inactive'
        response = Response({'available': reason is None, 'reason': reason})
        response['Cache-Control'] = 'private, no-store'
        return response

    def destroy(self, request, *args, **kwargs):
        """Permanently delete a user and everything that cascades from them.

        Admin only. Note that permission_classes on this ViewSet is AllowAny, so
        without this gate DELETE /api/users/<id>/ would be reachable by anyone.

        This is irreversible: it takes the user's answers, required questions,
        pictures, results, conversations, messages, posts, reports and notifications
        with it (see the CASCADE relations on api.models). Use restrict/ban instead
        when the account should merely be blocked.
        """
        admin = _resolve_acting_admin(request)
        if not admin:
            return Response({'error': 'Admin only'}, status=status.HTTP_403_FORBIDDEN)

        user = self.get_object()

        if str(user.id) == str(admin.id):
            return Response(
                {'error': 'You cannot delete the account you are signed in as.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Snapshot before the row disappears, so the response and the audit log can
        # name what was removed.
        deleted_label = user.email or user.username or str(user.id)
        deleted_id = str(user.id)

        with transaction.atomic():
            total_rows, rows_by_model = user.delete()

        logger.warning(
            'ADMIN DELETE USER: %s (%s) deleted by %s (%s); %s rows removed: %s',
            deleted_label, deleted_id, admin.email, admin.id, total_rows, rows_by_model,
        )

        return Response(
            {
                'status': 'user deleted',
                'deleted_user_id': deleted_id,
                'deleted_user': deleted_label,
                'deleted_rows': total_rows,
                'deleted_by_model': rows_by_model,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['get'])
    def me(self, request):
        """Get current user's profile"""
        if not request.user.is_authenticated:
            return Response({'error': 'Authentication required'}, status=401)

        # Built directly rather than via get_serializer(), so the note context must be
        # passed explicitly or the user loses their own notes on their own profile.
        serializer = DetailedUserSerializer(
            request.user,
            context={'request': request, 'note_visible_author_ids': NoteVisibilityResolver(request.user)},
        )
        return Response(serializer.data)

    # ----- Picture gallery (up to UserPicture.MAX_PER_USER per user) -----

    def _resync_primary_photo(self, user):
        """Set user.profile_photo to the URL of the order=0 picture (or None if no pictures).

        Emits a primary_photo_changed activity when one photo replaces another as primary. A
        first photo is already announced by photo_added, and removing the last one is not news.
        """
        primary = user.pictures.order_by('order', 'created_at').first()
        new_url = primary.image_url if primary else None
        if user.profile_photo != new_url:
            previous_url = user.profile_photo
            user.profile_photo = new_url
            user.save(update_fields=['profile_photo'])
            if previous_url and primary:
                try:
                    FeedActivity.objects.create(
                        user=user,
                        kind='primary_photo_changed',
                        payload={'image_url': new_url, 'picture_id': str(primary.id)},
                    )
                except Exception as e:
                    logger.warning(f'Could not record primary_photo_changed activity: {e}')

    @action(detail=True, methods=['get', 'post'], url_path='pictures')
    def pictures(self, request, pk=None):
        """GET: list this user's pictures. POST {image_url}: append a new picture."""
        from .serializers import UserPictureSerializer
        user = self.get_object()
        if request.method == 'GET':
            serializer = UserPictureSerializer(user.pictures.all(), many=True)
            return Response(serializer.data)

        # POST
        image_url = request.data.get('image_url')
        if not image_url:
            return Response({'error': 'image_url is required'}, status=status.HTTP_400_BAD_REQUEST)
        existing_count = user.pictures.count()
        if existing_count >= UserPicture.MAX_PER_USER:
            return Response(
                {'error': f'Maximum of {UserPicture.MAX_PER_USER} pictures per user.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Append at the next order slot
        next_order = existing_count
        picture = UserPicture.objects.create(user=user, image_url=image_url, order=next_order)
        # Submit to moderation queue (mirrors existing single-photo flow)
        try:
            PictureModeration.objects.create(user=user, picture_url=image_url, status='pending')
        except Exception as e:
            logger.warning(f'Could not create moderation record: {e}')
        # Auto-feed: emit a photo_added activity
        try:
            FeedActivity.objects.create(
                user=user,
                kind='photo_added',
                payload={'image_url': image_url, 'picture_id': str(picture.id)},
            )
        except Exception as e:
            logger.warning(f'Could not record photo_added activity: {e}')
        self._resync_primary_photo(user)
        return Response(UserPictureSerializer(picture).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='pictures/reorder')
    def reorder_pictures(self, request, pk=None):
        """POST {order: [picture_id, ...]} — set the gallery order. Must include all current pictures."""
        from .serializers import UserPictureSerializer
        user = self.get_object()
        order_ids = request.data.get('order')
        if not isinstance(order_ids, list) or not order_ids:
            return Response({'error': 'order must be a non-empty list of picture IDs'},
                            status=status.HTTP_400_BAD_REQUEST)
        existing = {str(p.id): p for p in user.pictures.all()}
        if set(order_ids) != set(existing.keys()):
            return Response(
                {'error': 'order must contain every existing picture id exactly once'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Two-pass to avoid the unique_together (user, order) collision
        for pic in existing.values():
            pic.order = pic.order + 1000  # temporary unique offset
            pic.save(update_fields=['order'])
        for new_order, pid in enumerate(order_ids):
            pic = existing[pid]
            pic.order = new_order
            pic.save(update_fields=['order'])
        self._resync_primary_photo(user)
        serializer = UserPictureSerializer(user.pictures.order_by('order'), many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['delete'], url_path=r'pictures/(?P<picture_id>[0-9a-fA-F-]{36})')
    def delete_picture(self, request, pk=None, picture_id=None):
        """Remove one picture, then reflow remaining orders to be contiguous (0..n-1)."""
        user = self.get_object()
        try:
            picture = user.pictures.get(id=picture_id)
        except UserPicture.DoesNotExist:
            return Response({'error': 'Picture not found'}, status=status.HTTP_404_NOT_FOUND)
        picture_id_str = str(picture.id)
        picture.delete()
        # Take the photo out of the feed as well; its activity otherwise kept showing a photo
        # the person had already removed.
        try:
            FeedActivity.objects.filter(
                user=user, kind__in=PHOTO_ACTIVITY_KINDS, payload__picture_id=picture_id_str,
            ).delete()
        except Exception as e:
            logger.warning(f'Could not remove feed activity for deleted picture: {e}')
        # Reflow orders to keep them contiguous
        remaining = list(user.pictures.order_by('order', 'created_at'))
        for new_order, pic in enumerate(remaining):
            if pic.order != new_order:
                pic.order = new_order
                pic.save(update_fields=['order'])
        self._resync_primary_photo(user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def get_admin(self, request):
        """Get the first admin user's ID for contact purposes"""
        admin = User.objects.filter(is_admin=True, is_active=True).first()
        if admin:
            return Response({'id': str(admin.id), 'first_name': admin.first_name or admin.username})
        return Response({'error': 'No admin found'}, status=404)

    @action(detail=False, methods=['get'])
    def online(self, request):
        """Get online users (active within last 5 minutes)"""
        five_minutes_ago = timezone.now() - timedelta(minutes=5)
        online_users = self.get_queryset().filter(last_active__gte=five_minutes_ago)
        serializer = self.get_serializer(online_users, many=True)
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        """Override update to check for restricted words in profile fields"""
        return self._check_restricted_and_update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        """Override partial_update to check for restricted words in profile fields"""
        kwargs['partial'] = True
        return self._check_restricted_and_update(request, *args, **kwargs)

    def _check_restricted_and_update(self, request, *args, **kwargs):
        """Check text fields for restricted words before updating user profile"""
        from api.utils.word_filter import validate_text_fields

        fields_to_check = {}
        for field in ('username', 'first_name', 'last_name', 'tagline', 'bio'):
            if field in request.data:
                fields_to_check[field] = request.data[field]

        if fields_to_check:
            has_restricted, found_words = validate_text_fields(**fields_to_check)
            if has_restricted:
                user = self.get_object()
                user.is_banned = True
                user.ban_reason = f'Restricted words detected in profile update: {", ".join(found_words)}'
                user.ban_date = timezone.now()
                user.save(update_fields=['is_banned', 'ban_reason', 'ban_date'])
                return Response({
                    'error': f'Your profile contains restricted words: {", ".join(found_words)}',
                    'is_banned': True
                }, status=status.HTTP_400_BAD_REQUEST)

        # Snapshot the bio BEFORE the update so we can detect a real change.
        prior_bio = None
        try:
            target = self.get_object()
            prior_bio = target.bio
        except Exception:
            prior_bio = None

        response = super().update(request, *args, **kwargs)

        # Auto-feed: emit a bio_updated activity if bio actually changed.
        try:
            if 'bio' in request.data and response.status_code in (200, 202):
                target.refresh_from_db(fields=['bio'])
                new_bio = target.bio or ''
                if (prior_bio or '') != new_bio:
                    FeedActivity.objects.create(
                        user=target,
                        kind='bio_updated',
                        payload={'snippet': new_bio[:160]},
                    )
        except Exception as e:
            logger.warning(f'Could not record bio_updated activity: {e}')

        return response

    @action(detail=True, methods=['post'])
    def update_online_status(self, request, pk=None):
        """Update user's online status"""
        user = self.get_object()

        # Update last_active timestamp (is_online is now a computed property)
        user.last_active = timezone.now()
        user.save(update_fields=['last_active'])

        # Also update the old UserOnlineStatus model if it exists (for backwards compatibility)
        online_status, created = UserOnlineStatus.objects.get_or_create(user=user)
        online_status.is_online = request.data.get('is_online', False)
        online_status.last_activity = timezone.now()
        online_status.save()

        return Response({'status': 'updated'})

    @action(detail=False, methods=['get'])
    def admin_profiles(self, request):
        """Lightweight user list for admin dashboard"""
        _expire_temporary_restrictions()
        users = list(User.objects.all().annotate(
            has_pending_reports=Exists(
                UserReport.objects.filter(
                    reported_user_id=OuterRef('id'),
                    status='pending'
                )
            ),
            answered_question_count=Count('answers', distinct=True),
        ).values(
            'id', 'username', 'first_name', 'last_name', 'email',
            'age', 'live', 'date_joined', 'is_banned', 'is_admin',
            'questions_answered_count', 'restriction_type', 'restriction_duration',
            'restriction_reason', 'restriction_reason_detail', 'restriction_date', 'profile_photo',
            'has_pending_reports', 'answered_question_count',
            'is_dummy', 'require_approval_for_likes',
        ))

        answer_map = defaultdict(dict)
        user_ids = [user['id'] for user in users]
        profile_answers = UserAnswer.objects.filter(
            user_id__in=user_ids,
            question__question_number__in=mq.PROFILE_SUMMARY_QUESTION_NUMBERS,
        ).select_related('question').only('user_id', 'me_answer', 'question__question_name', 'question__text')
        for answer in profile_answers:
            key = profile_answer_key(answer.question)
            if key:
                answer_map[answer.user_id][key] = answer.me_answer

        for user in users:
            user['questions_answered_count'] = user.pop('answered_question_count')
            user['question_answers'] = answer_map.get(user['id'], {})
            # Same rule as is_dummy_user(): the flag, or the legacy email domain.
            user['is_dummy'] = user['is_dummy'] or (user['email'] or '').lower().endswith(
                f'@{DUMMY_EMAIL_DOMAIN}'
            )

        return Response(users)

    @action(detail=False, methods=['get'])
    def restricted(self, request):
        """Get restricted users (admin only) - all banned/restricted users"""
        _expire_temporary_restrictions()
        restricted_users = User.objects.filter(is_banned=True).order_by('-restriction_date', 'username')
        serializer = self.get_serializer(restricted_users, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def reported(self, request):
        """Get reported users (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        # Get users who have been reported
        reported_users = User.objects.filter(
            reports_received__isnull=False
        ).distinct()
        serializer = self.get_serializer(reported_users, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def restrict(self, request, pk=None):
        """Restrict a user (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        user = self.get_object()
        restriction_type = request.data.get('restriction_type', 'temporary')
        duration = request.data.get('duration', 30)
        reason = request.data.get('reason', 'admin_restriction')
        reason_detail = request.data.get('reason_detail', '')

        _apply_user_restriction(user, restriction_type, duration, reason, reason_detail)

        return Response({'status': 'user restricted'})

    @action(detail=True, methods=['post'])
    def remove_restriction(self, request, pk=None):
        """Remove restriction from a user (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        user = self.get_object()
        description = request.data.get('description', '')

        _remove_user_restriction(user, description)

        # Also dismiss any pending reports for this user, storing the description as moderator notes
        update_fields = {'status': 'dismissed', 'resolved_at': timezone.now()}
        if description:
            update_fields['moderator_notes'] = description
        UserReport.objects.filter(
            reported_user=user,
            status='pending'
        ).update(**update_fields)

        return Response({'status': 'restriction removed'})

    @staticmethod
    def _dummy_approval_counts():
        dummies = all_dummy_users_queryset()
        total = dummies.count()
        approval_on = dummies.filter(require_approval_for_likes=True).count()
        return {'total': total, 'approval_on': approval_on, 'approval_off': total - approval_on}

    @action(detail=False, methods=['get', 'post'])
    def dummy_approval(self, request):
        """Admin only. GET: how many dummies require approval for likes.
        POST {user_id, require_approval_for_likes}: set it on every dummy."""
        if not _resolve_acting_admin(request):
            return Response({'error': 'Admin only'}, status=status.HTTP_403_FORBIDDEN)

        if request.method == 'GET':
            return Response(self._dummy_approval_counts())

        enabled = request.data.get('require_approval_for_likes')
        if not isinstance(enabled, bool):
            return Response(
                {'error': 'require_approval_for_likes must be true or false'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        updated = all_dummy_users_queryset().update(require_approval_for_likes=enabled)
        return Response({'updated': updated, **self._dummy_approval_counts()})

    @action(detail=False, methods=['get', 'put'], url_path='results_filters')
    def results_filters(self, request):
        """The viewer's last applied Results filters. GET returns them, PUT {filters} replaces them.
        Kept off UserSerializer so one person's filters never ride along in another's profile."""
        viewer, _ = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
        if request.method == 'GET':
            return Response({'filters': viewer.results_filters or {}})
        try:
            cleaned = clean_results_filters(request.data.get('filters'))
            edits = request.data.get('answer_exclusions', {})
            if not isinstance(edits, dict):
                raise ValueError('answer_exclusions must be an object')
            if edits and not request.user.is_authenticated:
                return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
            edits = {UUID(answer_id): values for answer_id, values in edits.items()}
            with transaction.atomic():
                owner = User.objects.select_for_update().get(pk=viewer.pk)
                answers = UserAnswer.objects.select_for_update().filter(
                    user=owner, pk__in=edits, question__is_disabled=False,
                ).select_related('question')
                updates = []
                for answer in answers:
                    answer.excluded_answer_values = _normalize_excluded_answer_values(
                        edits[answer.id], question=answer.question,
                        own_answer=_exclusion_blocked_for_answer(answer),
                    )
                    updates.append(answer)
                if len(updates) != len(edits):
                    raise ValueError('An exclusion question is no longer available')
                UserAnswer.objects.bulk_update(updates, ['excluded_answer_values'])
                if request.data.get('match_ranges'):
                    if not request.user.is_authenticated:
                        raise ValueError('Sign in to edit match preferences.')
                    from .question_editor import apply_filter_ranges
                    apply_filter_ranges(owner, request.data['match_ranges'])
                fields = ['results_filters']
                if 'ideal_match_questions' in request.data:
                    if not request.user.is_authenticated:
                        raise ValueError('Sign in to edit match preferences.')
                    owner.ideal_match_questions = _clean_ideal_match_questions(request.data['ideal_match_questions'])
                    fields.append('ideal_match_questions')
                owner.results_filters = cleaned
                owner.save(update_fields=fields)
        except (TypeError, ValueError, ValidationError) as exc:
            detail = exc.detail if isinstance(exc, ValidationError) else str(exc)
            if isinstance(detail, list):
                detail = detail[0]
            return Response({'error': str(detail)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'filters': cleaned})

    @action(detail=False, methods=['get', 'post'])
    def active_limits(self, request):
        """Admin only. GET: enabled and disabled dummy and question counts.
        POST {user_id, dummies?, questions?}: keep the youngest N dummies and the first N
        questions enabled, disable the rest, and rescore compatibility in the background."""
        if not _resolve_acting_admin(request):
            return Response({'error': 'Admin only'}, status=status.HTTP_403_FORBIDDEN)

        if request.method == 'GET':
            return Response(active_limits_service.active_limit_counts())

        limits = {}
        for key in ('dummies', 'questions'):
            value = request.data.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return Response(
                    {'error': f'{key} must be a non-negative whole number'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            limits[key] = value
        if not limits:
            return Response({'error': 'Pass dummies and/or questions'}, status=status.HTTP_400_BAD_REQUEST)

        result = {}
        if 'dummies' in limits:
            result['dummies'] = active_limits_service.apply_dummy_limit(limits['dummies'])
        if 'questions' in limits:
            result['questions'] = active_limits_service.apply_question_limit(limits['questions'])
        active_limits_service.invalidate_question_state()
        active_limits_service.recalculate_enabled_users_in_background()
        return Response({**result, **active_limits_service.active_limit_counts(), 'rescoring': True})

    @action(detail=True, methods=['post'])
    def set_approval(self, request, pk=None):
        """Admin only. POST {user_id, require_approval_for_likes}: set it on one user.
        user_id is the acting admin; the target is the user in the URL."""
        if not _resolve_acting_admin(request):
            return Response({'error': 'Admin only'}, status=status.HTTP_403_FORBIDDEN)

        enabled = request.data.get('require_approval_for_likes')
        if not isinstance(enabled, bool):
            return Response(
                {'error': 'require_approval_for_likes must be true or false'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user = self.get_object()
        user.require_approval_for_likes = enabled
        user.save(update_fields=['require_approval_for_likes'])
        return Response({'id': str(user.id), 'require_approval_for_likes': enabled})

    @action(detail=False, methods=['get'])
    def search(self, request):
        """Search users by name, username, or email"""
        query = request.query_params.get('q', '').strip()

        if not query or len(query) < 2:
            return Response({'results': []})

        # Optional result limit
        try:
            limit = int(request.query_params.get('limit', 10))
        except ValueError:
            limit = 10
        limit = max(1, min(limit, 25))

        # Search across multiple fields
        users = User.objects.filter(
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(username__icontains=query) |
            Q(email__icontains=query),
            is_banned=False,
            is_disabled=False,
        ).distinct()[:limit]

        serializer = self.get_serializer(users, many=True)
        return Response({'results': serializer.data})

    @action(detail=False, methods=['get'])
    def compatible(self, request):
        """Get users compatible with the current user"""
        # Allow user_id parameter for frontend compatibility
        user_id_param = request.query_params.get('user_id')
        authenticated_viewer = request.user.is_authenticated
        if user_id_param and not authenticated_viewer:
            # NB: this used to do `User = get_user_model()` here, which made
            # `User` a function-local name for the whole of compatible() and
            # raised UnboundLocalError on every later `User.…` reference when
            # user_id wasn't supplied. `User` is already imported at module
            # level, so just use that.
            try:
                request.user = User.objects.get(id=user_id_param)
                print(f"Using provided user ID: {request.user.username} (ID: {request.user.id})")
            except User.DoesNotExist:
                return Response({'error': 'User not found'}, status=404)
        elif not request.user.is_authenticated:
            return Response({'error': 'Authentication required'}, status=401)
        if request.user.is_disabled:
            return Response({'error': 'User not found'}, status=404)

            # Get filter parameters
        compatibility_type = request.query_params.get('compatibility_type', 'overall_compatibility')
        min_compatibility = float(request.query_params.get('min_compatibility', 0))
        max_compatibility = float(request.query_params.get('max_compatibility', 100))
        ranges_param = request.query_params.get('compatibility_ranges')
        try:
            ranges = active_compatibility_ranges(clean_compatibility_ranges(json.loads(ranges_param))) if ranges_param is not None else None
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        required_only = request.query_params.get('required_only', 'false').lower() == 'true'
        _raw_scope = request.query_params.get('required_scope', 'my')
        required_scope = (_raw_scope or 'my').lower()
        if required_scope not in ('my', 'their'):
            required_scope = 'my'
        sort_by = request.query_params.get('sort', 'overall_compatibility')  # New: support sorting by required
        if required_only and required_scope == 'their' and not sort_by.startswith('required_'):
            sort_by = 'required_im_compatible_with'

        # Get age and distance filter parameters
        min_age = request.query_params.get('min_age')
        max_age = request.query_params.get('max_age')
        min_distance = request.query_params.get('min_distance')
        max_distance = request.query_params.get('max_distance')

        if min_age:
            min_age = int(min_age)
        if max_age:
            max_age = int(max_age)
        if min_distance:
            min_distance = int(min_distance)
        if max_distance:
            max_distance = int(max_distance)

        # Get tag filter parameters
        tags = request.query_params.getlist('tags')  # Get multiple tag values
        print(f"🔍 Tag filters: {tags}")

        # Get required/pending filter parameters (for server-side filtering)
        filter_required = request.query_params.get('filter_required', 'false').lower() == 'true'
        filter_pending = request.query_params.get('filter_pending', 'false').lower() == 'true'
        filter_their_required = request.query_params.get('filter_their_required', 'false').lower() == 'true'
        filter_their_pending = request.query_params.get('filter_their_pending', 'false').lower() == 'true'
        print(f"🔍 Required filters: required={filter_required}, pending={filter_pending}, their_required={filter_their_required}, their_pending={filter_their_pending}")
        print(f"🔍 Age filters: min={min_age}, max={max_age}")
        print(f"🔍 Distance filters: min={min_distance}, max={max_distance}")

        # Get search parameters
        search_term = request.query_params.get('search', '').strip()
        search_field = request.query_params.get('search_field', 'name').strip()
        print(f"🔍 Search: term='{search_term}', field='{search_field}'")

        explicit_search = bool(
            authenticated_viewer and not request.user.is_banned and search_term
            and search_field in {'name', 'username', 'live', 'bio'}
        )
        if explicit_search:
            return _people_search(request.user, search_term, search_field, request.query_params)
        match_filter = Q()

        # Get pagination parameters
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 15))
        offset = (page - 1) * page_size

        print(f"🔍 === COMPATIBLE ENDPOINT CALLED ===")
        print(f"   User: {request.user.id}")
        print(f"   RAW query required_scope={_raw_scope!r}, required_only={required_only}, required_scope={required_scope!r}, sort={request.query_params.get('sort', '')!r}")
        logger.info(f"Compatible users request for user {request.user.id}")
        logger.info(f"Filters: type={compatibility_type}, min={min_compatibility}, max={max_compatibility}, required_only={required_only}")
        logger.info(f"Pagination: page={page}, size={page_size}, offset={offset}")

        try:
            from django.db.models import Case, When, FloatField, BooleanField
            from django.db import models
            from .models import Compatibility
            from .serializers import SimpleUserSerializer

            compatibility_field = {
                'overall_compatibility': 'overall_compatibility',
                'compatible_with_me': 'compatible_with_me',
                'im_compatible_with': 'im_compatible_with',
                'required_overall_compatibility': 'required_overall_compatibility',
                'required_compatible_with_me': 'required_compatible_with_me',
                'required_im_compatible_with': 'required_im_compatible_with',
            }.get(compatibility_type, 'overall_compatibility')

            # The four tag chips (My/Their Complete/Pending) need this branch just as much as
            # the Required Questions toggle does: `missing_required` is computed inside it, and
            # so is the filtering that consumes it. Keyed to the toggle alone, ticking a chip
            # returned every user with `missing_required` unset — the list was unfiltered while
            # the UI coloured every card as though it had qualified.
            apply_required_filter = (
                required_only
                or filter_required
                or filter_pending
                or filter_their_required
                or filter_their_pending
            )

            # Determine which field to use for sorting
            if sort_by.startswith('required_'):
                # Sorting by required compatibility
                if sort_by == 'required_compatible_with_me':
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='required_compatible_with_me'),
                        default='required_im_compatible_with',
                        output_field=FloatField()
                    )
                elif sort_by == 'required_im_compatible_with':
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='required_im_compatible_with'),
                        default='required_compatible_with_me',
                        output_field=FloatField()
                    )
                else:  # required_overall_compatibility
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='required_overall_compatibility'),
                        default='required_overall_compatibility',
                        output_field=FloatField()
                    )
            else:
                # Use pre-calculated compatibilities for instant ranking of ALL users
                if compatibility_type == 'compatible_with_me':
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='compatible_with_me'),
                        default='im_compatible_with',
                        output_field=FloatField()
                    )
                elif compatibility_type == 'im_compatible_with':
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='im_compatible_with'),
                        default='compatible_with_me',
                        output_field=FloatField()
                    )
                else:
                    compatibility_score_expression = Case(
                        When(user1=request.user, then='overall_compatibility'),
                        default='overall_compatibility',
                        output_field=FloatField()
                    )

            # When required_scope=their, sort by "their required" score (compatibility on other user's required only)
            if apply_required_filter and required_scope == 'their':
                compatibility_score_expression = Case(
                    When(user1=request.user, then='their_required_compatibility'),
                    default='required_compatible_with_me',
                    output_field=FloatField()
                )

            # When required_only is enabled, we need to sort by completeness first, then by required compatibility
            if apply_required_filter and sort_by.startswith('required_'):
                # Completeness: for "my" = what % of MY required did THEY answer; for "their" = what % of THEIR required did I answer
                annotate_kwargs = dict(
                    other_user_id=Case(
                        When(user1=request.user, then='user2__id'),
                        default='user1__id'
                    ),
                    compatibility_score=compatibility_score_expression,
                    their_completeness=Case(
                        When(user1=request.user, then='user2_required_completeness'),
                        default='user1_required_completeness',
                        output_field=FloatField()
                    ),
                    my_completeness_toward_them=Case(
                        When(user1=request.user, then='user1_required_completeness'),
                        default='user2_required_completeness',
                        output_field=FloatField()
                    )
                )
                if required_scope == 'their':
                    compatibilities = Compatibility.objects.filter(
                        Q(user1=request.user) | Q(user2=request.user)
                    ).select_related('user1', 'user2').annotate(**annotate_kwargs).order_by('-my_completeness_toward_them', '-compatibility_score', 'id')
                else:
                    compatibilities = Compatibility.objects.filter(
                        Q(user1=request.user) | Q(user2=request.user)
                    ).select_related('user1', 'user2').annotate(**annotate_kwargs).order_by('-their_completeness', '-compatibility_score', 'id')
            else:
                # Required toggle is off, so rank by the compatibility percentage on the card.
                # Completeness only orders the list when that toggle is on.
                compatibilities = Compatibility.objects.filter(
                    Q(user1=request.user) | Q(user2=request.user)
                ).select_related('user1', 'user2').annotate(
                    # Determine which user is the "other" user and get the right compatibility score
                    other_user_id=Case(
                        When(user1=request.user, then='user2__id'),
                        default='user1__id'
                    ),
                    compatibility_score=compatibility_score_expression,
                ).order_by('-compatibility_score', 'id')

            compatibilities = compatibilities.exclude(
                Q(user1=request.user, user2__is_disabled=True) |
                Q(user2=request.user, user1__is_disabled=True)
            )

            # Score each requested category independently of the sort annotation.
            if not apply_required_filter:
                if ranges is not None:
                    for kind, (low, high) in ranges.items():
                        field = 'overall_compatibility' if kind == 'overall' else kind
                        flipped = {
                            'compatible_with_me': 'im_compatible_with',
                            'im_compatible_with': 'compatible_with_me',
                        }.get(kind, field)
                        match_filter &= (
                            Q(user1=request.user, **{f'{field}__range': (low, high)})
                            | Q(user2=request.user, **{f'{flipped}__range': (low, high)})
                        )
                else:
                    if min_compatibility > 0:
                        match_filter &= Q(compatibility_score__gte=min_compatibility)
                    if max_compatibility < 100:
                        match_filter &= Q(compatibility_score__lte=max_compatibility)

            # Apply tag filters (Liked, Saved, etc.). Skip when Required/Pending/Their Required/Their Pending
            # are in use: those filters only use required/pending logic, not UserResult tags.
            using_required_pending_filters = filter_required or filter_pending or filter_their_required or filter_their_pending
            if tags and not using_required_pending_filters:
                from .models import UserResult
                print(f"🔍 Applying tag filters: {tags}")
                
                # Get user IDs that match the tag criteria
                tag_filtered_user_ids = set()
                not_approved_exclude_ids = set()
                has_not_approved_tag = False
                
                for tag in tags:
                    tag_lower = tag.lower()
                    # Required/Pending/Their Required/Their Pending are filter flags, not UserResult tags - don't filter compatibilities by them
                    if tag_lower in ('required', 'pending', 'their required', 'their pending'):
                        continue
                    print(f"🔍 Processing tag: {tag_lower}")
                    
                    if tag_lower == 'liked':
                        # Users I have liked
                        liked_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag='like'
                        ).values_list('result_user_id', flat=True)
                        tag_filtered_user_ids.update(liked_user_ids)
                        print(f"🔍 Found {len(liked_user_ids)} liked users")
                        
                    elif tag_lower == 'approved':
                        # Users I have approved
                        approved_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag='approve'
                        ).values_list('result_user_id', flat=True)
                        tag_filtered_user_ids.update(approved_user_ids)
                        print(f"🔍 Found {len(approved_user_ids)} approved users")
                        
                    elif tag_lower == 'matched':
                        # Users I have liked AND who have liked me (mutual likes)
                        my_liked_users = set(UserResult.objects.filter(
                            user=request.user,
                            tag='like'
                        ).values_list('result_user_id', flat=True))
                        
                        users_who_liked_me = set(UserResult.objects.filter(
                            result_user=request.user,
                            tag='like'
                        ).values_list('user_id', flat=True))
                        
                        matched_user_ids = my_liked_users.intersection(users_who_liked_me)
                        tag_filtered_user_ids.update(matched_user_ids)
                        print(f"🔍 Found {len(matched_user_ids)} matched users")
                        
                    elif tag_lower == 'saved':
                        # Users I have saved
                        saved_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag='save'
                        ).values_list('result_user_id', flat=True)
                        tag_filtered_user_ids.update(saved_user_ids)
                        print(f"🔍 Found {len(saved_user_ids)} saved users")
                        
                    elif tag_lower == 'hidden':
                        # Users I have hidden
                        hidden_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag='hide'
                        ).values_list('result_user_id', flat=True)
                        tag_filtered_user_ids.update(hidden_user_ids)
                        print(f"🔍 Found {len(hidden_user_ids)} hidden users")
                        
                    elif tag_lower == 'approved me':
                        # Users who have approved me (tagged me as approve)
                        approved_me_user_ids = UserResult.objects.filter(
                            result_user=request.user,
                            tag='approve'
                        ).values_list('user_id', flat=True)
                        tag_filtered_user_ids.update(approved_me_user_ids)
                        print(f"🔍 Found {len(approved_me_user_ids)} users who approved me")
                        
                    elif tag_lower == 'liked me':
                        # Users who have liked me (tagged me as like)
                        liked_me_user_ids = UserResult.objects.filter(
                            result_user=request.user,
                            tag='like'
                        ).values_list('user_id', flat=True)
                        tag_filtered_user_ids.update(liked_me_user_ids)
                        print(f"🔍 Found {len(liked_me_user_ids)} users who liked me")
                        
                    elif tag_lower == 'not approved':
                        # Users I have NOT approved (exclude users I've tagged as approve)
                        has_not_approved_tag = True
                        approved_by_me_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag='approve'
                        ).values_list('result_user_id', flat=True)
                        not_approved_exclude_ids = set(approved_by_me_user_ids)
                        print(f"🔍 Will exclude {len(not_approved_exclude_ids)} users I have approved")
                        
                    else:
                        # Handle other tags
                        other_tag_user_ids = UserResult.objects.filter(
                            user=request.user,
                            tag=tag_lower
                        ).values_list('result_user_id', flat=True)
                        tag_filtered_user_ids.update(other_tag_user_ids)
                        print(f"🔍 Found {len(other_tag_user_ids)} users with tag '{tag_lower}'")
                
                # Handle "Not Approved" tag - exclude approved users from compatibilities
                if has_not_approved_tag and not_approved_exclude_ids:
                    compatibilities = compatibilities.exclude(
                        Q(user1=request.user, user2__id__in=not_approved_exclude_ids) |
                        Q(user2=request.user, user1__id__in=not_approved_exclude_ids)
                    )
                    print(f"🔍 After excluding approved users: {compatibilities.count()} compatibilities remain")
                
                # Filter compatibilities to only include users that match tag criteria
                special_tag_names = {'required', 'pending', 'their required', 'their pending'}
                had_non_special_tags = any(tag.lower() not in special_tag_names for tag in tags)
                if tag_filtered_user_ids:
                    print(f"🔍 Tag filtered user IDs: {list(tag_filtered_user_ids)}")
                    compatibilities = compatibilities.filter(
                        Q(user1__id__in=tag_filtered_user_ids) | Q(user2__id__in=tag_filtered_user_ids)
                    )
                    print(f"🔍 After tag filtering: {compatibilities.count()} compatibilities remain")
                elif has_not_approved_tag:
                    # If only "Not Approved" tag is selected, we've already filtered by exclusion
                    print(f"🔍 Only 'Not Approved' tag selected, using exclusion filter")
                elif had_non_special_tags:
                    # Had real tags (Liked, Saved, etc.) but no users matched
                    print(f"🔍 No users match tag criteria, returning empty result")
                    return Response({
                        'results': [],
                        'count': 0,
                        'total_count': 0,
                        'page': page,
                        'page_size': page_size,
                        'has_next': False,
                        'message': 'No users match the selected tag filters'
                    })

            # Age constraints apply before pagination alongside the other match filters.
            if min_age is not None:
                match_filter &= (
                    Q(user1=request.user, user2__age__gte=min_age)
                    | Q(user2=request.user, user1__age__gte=min_age)
                )
            if max_age is not None:
                match_filter &= (
                    Q(user1=request.user, user2__age__lte=max_age)
                    | Q(user2=request.user, user1__age__lte=max_age)
                )

            # Exclude hidden users unless explicitly filtering for them
            # This ensures we always return the requested number of non-hidden users per page
            is_filtering_for_hidden = tags and any(tag.lower() in ['hidden', 'hide'] for tag in tags)
            if search_term or not is_filtering_for_hidden:
                from .models import UserResult
                # Get IDs of users that the current user has hidden
                hidden_user_ids = UserResult.objects.filter(
                    user=request.user,
                    tag='hide'
                ).values_list('result_user_id', flat=True)

                hidden_user_ids = list(hidden_user_ids)
                if hidden_user_ids:
                    compatibilities = _exclude_users_from_results(
                        compatibilities, request.user, hidden_user_ids,
                    )
                    print(f"🚫 Excluded {len(hidden_user_ids)} hidden users from results")

            # Apply search filters
            if search_term:
                search_lower = search_term.lower()
                if search_field == 'name':
                    # Filter by first or last name (case-insensitive contains).
                    # Matching first_name alone made a last-name search return
                    # nothing at all rather than falling back.
                    compatibilities = compatibilities.filter(
                        Q(user1=request.user) & (
                            Q(user2__first_name__icontains=search_term) |
                            Q(user2__last_name__icontains=search_term)
                        ) |
                        Q(user2=request.user) & (
                            Q(user1__first_name__icontains=search_term) |
                            Q(user1__last_name__icontains=search_term)
                        )
                    )
                    print(f"🔍 Applied name search filter: '{search_term}'")
                elif search_field == 'username':
                    # Filter by username (case-insensitive contains)
                    compatibilities = compatibilities.filter(
                        Q(user1=request.user, user2__username__icontains=search_term) |
                        Q(user2=request.user, user1__username__icontains=search_term)
                    )
                    print(f"🔍 Applied username search filter: '{search_term}'")
                elif search_field == 'live':
                    # Filter by live location (case-insensitive contains)
                    compatibilities = compatibilities.filter(
                        Q(user1=request.user, user2__live__icontains=search_term) |
                        Q(user2=request.user, user1__live__icontains=search_term)
                    )
                    print(f"🔍 Applied live location search filter: '{search_term}'")
                elif search_field == 'bio':
                    # Filter by bio (case-insensitive contains)
                    compatibilities = compatibilities.filter(
                        Q(user1=request.user, user2__bio__icontains=search_term) |
                        Q(user2=request.user, user1__bio__icontains=search_term)
                    )
                    print(f"🔍 Applied bio search filter: '{search_term}'")

            hidden_ids = _match_excluded_user_ids(request.user, min_distance, max_distance)
            if hidden_ids:
                match_filter &= ~(
                    Q(user1=request.user, user2_id__in=hidden_ids)
                    | Q(user2=request.user, user1_id__in=hidden_ids)
                )
            compatibilities = compatibilities.filter(match_filter)

            if apply_required_filter:
                print(f"🔍 [required] ENTERING required_filter path: required_scope={required_scope!r}")

                # Filter out banned users at queryset level
                compatibilities = compatibilities.exclude(
                    Q(user1=request.user, user2__is_banned=True) |
                    Q(user2=request.user, user1__is_banned=True)
                )

                compatibilities = _exclude_incomplete_onboarding(compatibilities, request.user)

                compatibility_results = []

                for comp in compatibilities:
                    # Determine which user is the "other" user
                    other_user = comp.user2 if comp.user1 == request.user else comp.user1

                    compatibility_results.append({
                        'user': other_user,
                        'compatibility': {
                            'overall_compatibility': comp.overall_compatibility,
                            'compatible_with_me': comp.compatible_with_me if comp.user1 == request.user else comp.im_compatible_with,
                            'im_compatible_with': comp.im_compatible_with if comp.user1 == request.user else comp.compatible_with_me,
                            'mutual_questions_count': comp.mutual_questions_count,
                            **_required_compatibility_scores(comp, request.user),
                        },
                        'missing_required': False
                    })

                # Per-user required: from UserRequiredQuestion
                current_user_required_qids = set(
                    UserRequiredQuestion.objects.filter(
                        user=request.user, question__is_disabled=False,
                    ).values_list('question_id', flat=True)
                )

                missing_user_ids = []
                if current_user_required_qids:
                    print(f"🔍 Current user has {len(current_user_required_qids)} required questions (per-user required filter)")

                    other_user_ids = [item['user'].id for item in compatibility_results]
                    # For each other user: which of my required questions have they answered?
                    other_user_answers = UserAnswer.objects.filter(
                        user_id__in=other_user_ids,
                        question_id__in=current_user_required_qids
                    ).values_list('user_id', 'question_id')

                    user_answered_questions = defaultdict(set)
                    for user_id, question_id in other_user_answers:
                        user_answered_questions[str(user_id)].add(question_id)

                    for item in compatibility_results:
                        other_user_id = item['user'].id
                        answered_questions = user_answered_questions.get(str(other_user_id), set())
                        # missing_required = True if other user hasn't answered all questions I marked required
                        item['missing_required'] = not current_user_required_qids.issubset(answered_questions)
                        if item['missing_required']:
                            missing_user_ids.append(other_user_id)

                if missing_user_ids:
                    current_user_non_required_answers = list(
                        UserAnswer.objects.filter(
                            user=request.user
                        ).exclude(
                            question_id__in=current_user_required_qids
                        ).only(
                            'question_id',
                            'me_answer',
                            'me_open_to_all',
                            'me_importance',
                            'looking_for_answer',
                            'looking_for_open_to_all',
                            'looking_for_importance',
                            'excluded_answer_values',
                            'match_selected',
                        )
                    )

                    other_answers_qs = UserAnswer.objects.filter(
                        user_id__in=missing_user_ids
                    ).exclude(
                        question_id__in=current_user_required_qids
                    ).only(
                        'user_id',
                        'question_id',
                        'me_answer',
                        'me_open_to_all',
                        'me_importance',
                        'looking_for_answer',
                        'looking_for_open_to_all',
                        'looking_for_importance',
                        'excluded_answer_values',
                        'match_selected',
                    )

                    answers_by_user: dict[object, list[UserAnswer]] = defaultdict(list)
                    for answer in other_answers_qs:
                        answers_by_user[answer.user_id].append(answer)

                    # One query for everyone's required set. Without this the service call
                    # below issues two of its own per user — ~2,240 round trips for this page,
                    # which is what pushed the request past the 30s gateway timeout.
                    missing_required_qids = defaultdict(set)
                    for uid, qid in UserRequiredQuestion.objects.filter(
                        user_id__in=missing_user_ids
                    ).values_list('user_id', 'question_id'):
                        missing_required_qids[str(uid)].add(qid)

                    for item in compatibility_results:
                        if not item['missing_required']:
                            continue
                        other_answers = answers_by_user.get(item['user'].id, [])
                        item['compatibility_non_required'] = CompatibilityService.calculate_compatibility_between_users(
                            request.user,
                            item['user'],
                            exclude_required=True,
                            user1_answers=current_user_non_required_answers,
                            user2_answers=other_answers,
                            user1_required_qids=current_user_required_qids,
                            user2_required_qids=missing_required_qids.get(str(item['user'].id), set()),
                        )

                # their_missing_required: has current user answered all questions that OTHER user marked required?
                # Normalize all IDs to string for dict keys (UUID vs str can differ across DB/ORM)
                other_user_ids = [item['user'].id for item in compatibility_results]

                # Per-user required: from UserRequiredQuestion
                other_users_required_answered = UserRequiredQuestion.objects.filter(
                    user_id__in=other_user_ids, question__is_disabled=False,
                ).values_list('user_id', 'question_id')

                other_user_required_qids = defaultdict(set)
                for user_id, question_id in other_users_required_answered:
                    other_user_required_qids[str(user_id)].add(question_id)

                # Current user's answered question IDs (for subset check)
                current_user_answered_qids = set(
                    UserAnswer.objects.filter(user=request.user).values_list('question_id', flat=True)
                )

                their_missing_user_ids = []
                for item in compatibility_results:
                    other_user_id = item['user'].id
                    key = str(other_user_id).lower()
                    their_required_qids = other_user_required_qids.get(key, set())
                    if not their_required_qids:
                        their_required_qids = other_user_required_qids.get(str(other_user_id), set())
                    if their_required_qids:
                        # their_missing_required = True if current user hasn't answered all questions they marked required
                        item['their_missing_required'] = not their_required_qids.issubset(current_user_answered_qids)
                        if item['their_missing_required']:
                            their_missing_user_ids.append(other_user_id)
                    else:
                        # They have NO required questions: exclude from "Their Required" (only show people who have required AND I answered all)
                        item['their_missing_required'] = True

                # Calculate compatibility_non_required for Their Pending users (if not already calculated)
                if their_missing_user_ids:
                    their_pending_without_non_required = [
                        uid for uid in their_missing_user_ids
                        if uid not in missing_user_ids
                    ]

                    if their_pending_without_non_required:
                        # Reuse current_user_non_required_answers if already fetched, otherwise fetch now
                        if not missing_user_ids:
                            current_user_non_required_answers = list(
                                UserAnswer.objects.filter(
                                    user=request.user
                                ).exclude(
                                    question_id__in=current_user_required_qids
                                ).only(
                                    'question_id',
                                    'me_answer',
                                    'me_open_to_all',
                                    'me_importance',
                                    'looking_for_answer',
                                    'looking_for_open_to_all',
                                    'looking_for_importance',
                                    'excluded_answer_values',
                                    'match_selected',
                                )
                            )

                        their_pending_answers_qs = UserAnswer.objects.filter(
                            user_id__in=their_pending_without_non_required
                        ).exclude(
                            question_id__in=current_user_required_qids
                        ).only(
                            'user_id',
                            'question_id',
                            'me_answer',
                            'me_open_to_all',
                            'me_importance',
                            'looking_for_answer',
                            'looking_for_open_to_all',
                            'looking_for_importance',
                            'excluded_answer_values',
                            'match_selected',
                        )

                        their_pending_answers_by_user: dict[object, list[UserAnswer]] = defaultdict(list)
                        for answer in their_pending_answers_qs:
                            their_pending_answers_by_user[answer.user_id].append(answer)

                        for item in compatibility_results:
                            if not item.get('their_missing_required') or item.get('compatibility_non_required'):
                                continue  # Skip if not Their Pending or already has non-required
                            other_answers = their_pending_answers_by_user.get(item['user'].id, [])
                            item['compatibility_non_required'] = CompatibilityService.calculate_compatibility_between_users(
                                request.user,
                                item['user'],
                                exclude_required=True,
                                user1_answers=current_user_non_required_answers,
                                user2_answers=other_answers,
                                user1_required_qids=current_user_required_qids,
                                # Already fetched in bulk above for every other user.
                                user2_required_qids=other_user_required_qids.get(
                                    str(item['user'].id).lower(),
                                    other_user_required_qids.get(str(item['user'].id), set()),
                                ),
                            )

                # When required_scope=their, compute their_required_compatibility on the fly if missing/0 (e.g. never recalculated)
                if required_scope == 'their':
                    for item in compatibility_results:
                        try:
                            _refresh_their_required_score(item, request.user, item['user'])
                        except Exception:
                            logger.exception('Could not load the other user’s required compatibility')

                def get_sort_score(result: dict, use_their_required: bool = False) -> float:
                    # When required_scope=their, sort by their_required_compatibility (how well I match their required)
                    if use_their_required:
                        return float(result['compatibility'].get('their_required_compatibility', 0.0) or 0.0)
                    # Use non-required compatibility for Pending or Their Pending users
                    if (result.get('missing_required') or result.get('their_missing_required')) and result.get('compatibility_non_required'):
                        return float(result['compatibility_non_required'].get(compatibility_field, 0.0) or 0.0)
                    return float(result['compatibility'].get(compatibility_field, 0.0) or 0.0)

                if ranges is not None or not filter_their_required:
                    filtered_results = []
                    for result in compatibility_results:
                        if ranges is not None:
                            passes = all(
                                low <= _matching_required_score(result, kind, required_scope) <= high
                                for kind, (low, high) in ranges.items()
                            )
                        else:
                            passes = min_compatibility <= get_sort_score(
                                result, use_their_required=(required_scope == 'their'),
                            ) <= max_compatibility
                        if passes:
                            filtered_results.append(result)
                    compatibility_results = filtered_results

                # Apply Required/Pending/Their Required/Their Pending filters (server-side)
                # These filters are applied before pagination to ensure correct page counts
                if filter_required and not filter_pending:
                    # Show only users where missing_required is False (they answered all my required questions)
                    compatibility_results = [r for r in compatibility_results if not r.get('missing_required', False)]
                    print(f"🔍 Filtered to Required: {len(compatibility_results)} results")
                elif filter_pending and not filter_required:
                    # Show only users where missing_required is True (they haven't answered all my required questions)
                    compatibility_results = [r for r in compatibility_results if r.get('missing_required', False)]
                    print(f"🔍 Filtered to Pending: {len(compatibility_results)} results")
                # If both filter_required and filter_pending are True, show all (no filtering)

                if filter_their_required and not filter_their_pending:
                    # Show only users where their_missing_required is False (I answered all their required questions)
                    compatibility_results = [r for r in compatibility_results if not r.get('their_missing_required', False)]
                    their_required_usernames = [r['user'].username for r in compatibility_results]
                    print(f"🔍 Filtered to Their Required: {len(compatibility_results)} results: {their_required_usernames}")
                elif filter_their_pending and not filter_their_required:
                    # Show only users where their_missing_required is True (I haven't answered all their required questions)
                    compatibility_results = [r for r in compatibility_results if r.get('their_missing_required', False)]
                    print(f"🔍 Filtered to Their Pending: {len(compatibility_results)} results")
                # If both filter_their_required and filter_their_pending are True, show all (no filtering)

                # Sort: when required_scope=their use their_required_compatibility and their_missing_required; else use my required
                print(f"🔍 [required] BEFORE SORT: required_scope={required_scope!r}, result_count={len(compatibility_results)}")
                for i, r in enumerate(compatibility_results[:5]):
                    trc = r['compatibility'].get('their_required_compatibility')
                    rcm = r['compatibility'].get('required_compatible_with_me')
                    ric = r['compatibility'].get('required_im_compatible_with')
                    print(f"   [{i}] user={r['user'].id} their_required_compat={trc} required_cw_me={rcm} required_im_cw={ric}")
                if required_scope == 'their':
                    compatibility_results.sort(
                        key=lambda result: (
                            result.get('their_missing_required', False),
                            -get_sort_score(result, use_their_required=True),
                            str(result['user'].id)
                        )
                    )
                    print(f"🔍 [required] SORTED BY: their_missing_required, -their_required_compatibility, user_id")
                else:
                    compatibility_results.sort(
                        key=lambda result: (
                            result.get('missing_required', False),
                            -get_sort_score(result, use_their_required=False),
                            str(result['user'].id)
                        )
                    )
                    print(f"🔍 [required] SORTED BY: missing_required, -required_compat (my), user_id")
                for i, r in enumerate(compatibility_results[:5]):
                    trc = r['compatibility'].get('their_required_compatibility')
                    print(f"   AFTER SORT [{i}] user={r['user'].id} their_required_compat={trc}")
                order_ids = [str(r['user'].id) for r in compatibility_results[:10]]
                print(f"🔍 [required] FIRST 10 USER IDS IN ORDER: {order_ids}")

                total_users = len(compatibility_results)
                paginated_results = compatibility_results[offset:offset + page_size]
                page_ids = [str(r['user'].id) for r in paginated_results]
                print(f"🔍 [required] PAGE {page} (offset={offset}): returning user ids order: {page_ids}")

                response_data = []
                for result in paginated_results:
                    user_serializer = SimpleUserSerializer(result['user'])
                    response_item = {
                        'user': user_serializer.data,
                        'compatibility': result['compatibility'],
                        'missing_required': result.get('missing_required', False),
                        'their_missing_required': result.get('their_missing_required', False)
                    }
                    if result.get('compatibility_non_required'):
                        response_item['compatibility_non_required'] = result['compatibility_non_required']
                    response_data.append(response_item)

                logger.info(f"Returning {len(response_data)} compatible users with required filter applied")

                return Response({
                    'results': response_data,
                    'count': len(response_data),
                    'total_count': total_users,
                    'page': page,
                    'page_size': page_size,
                    'has_next': offset + page_size < total_users,
                    'message': f'Showing {len(response_data)} users from {total_users} total ranked by compatibility'
                })

            # Filter out banned users BEFORE pagination so we always get a full page
            compatibilities = compatibilities.exclude(
                Q(user1=request.user, user2__is_banned=True) |
                Q(user2=request.user, user1__is_banned=True)
            )

            compatibilities = _exclude_incomplete_onboarding(compatibilities, request.user)

            total_compatibilities = compatibilities.count()

            # Use pre-calculated results
            paginated_compatibilities = compatibilities[offset:offset + page_size]

            # Build response with pre-calculated data
            response_data = []
            for comp in paginated_compatibilities:
                # Determine which user is the "other" user
                other_user = comp.user2 if comp.user1 == request.user else comp.user1

                user_serializer = SimpleUserSerializer(other_user)
                is_user1 = comp.user1 == request.user
                item = {
                    'user': user_serializer.data,
                    'compatibility': {
                        'overall_compatibility': comp.overall_compatibility,
                        'compatible_with_me': comp.compatible_with_me if is_user1 else comp.im_compatible_with,
                        'im_compatible_with': comp.im_compatible_with if is_user1 else comp.compatible_with_me,
                        'mutual_questions_count': comp.mutual_questions_count,
                        **_required_compatibility_scores(comp, request.user),
                        'user1_required_completeness': comp.user1_required_completeness if is_user1 else comp.user2_required_completeness,
                        'user2_required_completeness': comp.user2_required_completeness if is_user1 else comp.user1_required_completeness,
                        'required_completeness_ratio': comp.required_completeness_ratio,
                    }
                }
                response_data.append(item)

            logger.info(f"Returning {len(response_data)} compatible users from pre-calculated data")

            return Response({
                'results': response_data,
                'count': len(response_data),
                'total_count': total_compatibilities,  # ALL users ranked by compatibility
                'page': page,
                'page_size': page_size,
                'has_next': offset + page_size < total_compatibilities,
                'message': f'Showing {len(response_data)} users from {total_compatibilities} total ranked by compatibility'
            })

        except Exception as e:
            logger.error(f"Error getting compatible users: {e}")
            return Response({
                'error': 'Failed to get compatible users'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'])
    def compatibility_with(self, request):
        """Get compatibility between two specific users"""
        from django.db.models import Q
        from .models import Compatibility

        user_id = request.query_params.get('user_id')
        other_user_id = request.query_params.get('other_user_id')

        if not user_id or not other_user_id:
            return Response({
                'error': 'Both user_id and other_user_id are required'
            }, status=400)

        try:
            # Find compatibility record between the two users (either direction)
            compatibility = Compatibility.objects.filter(
                Q(user1_id=user_id, user2_id=other_user_id) |
                Q(user1_id=other_user_id, user2_id=user_id)
            ).first()

            if not compatibility:
                return Response({
                    'error': 'No compatibility record found between these users'
                }, status=404)

            # Determine which user is user1/user2 to return the correct direction
            is_user1 = str(compatibility.user1_id) == str(user_id)

            # For completeness ratios (in DB):
            # - user1_required_completeness = mutual / user2_answered = "what % of user2's questions did user1 answer?"
            # - user2_required_completeness = mutual / user1_answered = "what % of user1's questions did user2 answer?"
            #
            # For display:
            # - "My Required" = "what % of MY questions did THEY answer?" (their completeness on my questions)
            # - "Their Required" = "what % of THEIR questions did I answer?" (my completeness on their questions)
            #
            # When current_user is user1: My Required = user2_completeness, Their Required = user1_completeness
            # When current_user is user2: My Required = user1_completeness, Their Required = user2_completeness

            # Compute per-user required mutual counts and scoped scores from
            # UserRequiredQuestion and UserAnswer. The stored Compatibility
            # columns only keep a subset of the scoped directional scores.
            from .models import UserRequiredQuestion, UserAnswer
            from .services.compatibility_service import CompatibilityService
            current_user_id = user_id
            other_user_id_val = other_user_id

            disabled_qids = active_limits_service.disabled_question_ids()
            current_required_qids = set(
                UserRequiredQuestion.objects.filter(user_id=current_user_id).values_list('question_id', flat=True)
            ) - disabled_qids
            other_required_qids = set(
                UserRequiredQuestion.objects.filter(user_id=other_user_id_val).values_list('question_id', flat=True)
            ) - disabled_qids
            current_answered_qids = set(
                UserAnswer.objects.filter(user_id=current_user_id).values_list('question_id', flat=True)
            ) - disabled_qids
            other_answered_qids = set(
                UserAnswer.objects.filter(user_id=other_user_id_val).values_list('question_id', flat=True)
            ) - disabled_qids
            current_answers = list(
                UserAnswer.objects.filter(user_id=current_user_id).select_related('question')
            )
            other_answers = list(
                UserAnswer.objects.filter(user_id=other_user_id_val).select_related('question')
            )
            current_answer_map = {answer.question_id: answer for answer in current_answers}
            other_answer_map = {answer.question_id: answer for answer in other_answers}

            def scoped_required_scores(required_qids):
                current_scope_answers = {
                    qid: current_answer_map[qid]
                    for qid in required_qids
                    if qid in current_answer_map
                }
                other_scope_answers = {
                    qid: other_answer_map[qid]
                    for qid in required_qids
                    if qid in other_answer_map
                }
                compatible_with_me, im_compatible_with, overall, _ = (
                    CompatibilityService._compute_scores_from_answer_maps(
                        current_scope_answers,
                        other_scope_answers,
                    )
                )
                return {
                    'compatible_with_me': compatible_with_me,
                    'im_compatible_with': im_compatible_with,
                    'overall_compatibility': overall,
                }

            my_required_scores = scoped_required_scores(current_required_qids)
            their_required_scores = scoped_required_scores(other_required_qids)

            # "My Required" count: how many of MY required questions have BOTH of us answered
            my_required_mutual = len(current_required_qids & current_answered_qids & other_answered_qids)
            my_required_total = len(current_required_qids & current_answered_qids)
            # "Their Required" count: how many of THEIR required questions have BOTH of us answered
            their_required_mutual = len(other_required_qids & current_answered_qids & other_answered_qids)
            their_required_total = len(other_required_qids & other_answered_qids)

            # Compute completeness percentages live instead of reading stale stored values
            # "Their Required" completeness = of THEIR required (that they answered), what % did I answer?
            live_their_completeness = (their_required_mutual / their_required_total) if their_required_total > 0 else (1.0 if len(other_required_qids) == 0 else 0.0)
            # "My Required" completeness = of MY required (that I answered), what % did THEY answer?
            live_my_completeness = (my_required_mutual / my_required_total) if my_required_total > 0 else (1.0 if len(current_required_qids) == 0 else 0.0)

            return Response({
                'overall_compatibility': compatibility.overall_compatibility,
                'compatible_with_me': compatibility.compatible_with_me if is_user1 else compatibility.im_compatible_with,
                'im_compatible_with': compatibility.im_compatible_with if is_user1 else compatibility.compatible_with_me,
                'mutual_questions_count': compatibility.mutual_questions_count,
                'required_overall_compatibility': compatibility.required_overall_compatibility,
                'required_compatible_with_me': compatibility.required_compatible_with_me if is_user1 else compatibility.required_im_compatible_with,
                'required_im_compatible_with': compatibility.required_im_compatible_with if is_user1 else compatibility.required_compatible_with_me,
                'their_required_compatibility': compatibility.their_required_compatibility if is_user1 else compatibility.required_compatible_with_me,
                # Scoped required compatibility from the requesting user's perspective.
                # My Required = only questions current user marked required.
                'my_required_overall_compatibility': my_required_scores['overall_compatibility'],
                'my_required_compatible_with_me': my_required_scores['compatible_with_me'],
                'my_required_im_compatible_with': my_required_scores['im_compatible_with'],
                # Their Required = only questions the viewed profile user marked required.
                'their_required_overall_compatibility': their_required_scores['overall_compatibility'],
                'their_required_compatible_with_me': their_required_scores['compatible_with_me'],
                'their_required_im_compatible_with': their_required_scores['im_compatible_with'],
                'required_mutual_questions_count': compatibility.required_mutual_questions_count,
                # Per-user required mutual counts for proper X/Y fractions
                'my_required_mutual_count': my_required_mutual,
                'my_required_total_count': my_required_total,
                'their_required_mutual_count': their_required_mutual,
                'their_required_total_count': their_required_total,
                # Live-computed completeness percentages
                # "My Required" = their completeness on MY questions (how many of my Qs did they answer?)
                # "Their Required" = my completeness on THEIR questions (how many of their Qs did I answer?)
                'user1_required_completeness': live_my_completeness,
                'user2_required_completeness': live_their_completeness,
            })
        except Exception as e:
            logger.error(f"Error getting compatibility: {e}")
            return Response({
                'error': 'Failed to get compatibility data'
            }, status=500)

    @action(detail=False, methods=['post'])
    def change_email(self, request):
        """Change user's email address (requires current password and current email)"""
        current_email = (request.data.get('current_email') or '').strip().lower()
        current_password = request.data.get('current_password')
        new_email = (request.data.get('new_email') or '').strip().lower()

        if not current_email or not current_password or not new_email:
            return Response({
                'error': 'Current email, current password, and new email are required'
            }, status=400)

        # Find user by current email
        try:
            user = User.objects.get(email=current_email)
        except User.DoesNotExist:
            return Response({'error': 'Invalid credentials'}, status=400)

        # Verify password
        if not user.check_password(current_password):
            return Response({'current_password': ['Current password is incorrect.']}, status=400)

        # Check if new email is already in use by another user
        if User.objects.filter(email=new_email).exclude(id=user.id).exists():
            return Response({'new_email': ['This email is already in use by another account.']}, status=400)

        # Update email and username (since we use email as username)
        user.email = new_email
        user.username = new_email
        if settings.EMAIL_VERIFICATION_REQUIRED:
            user.email_verified = False
            user.email_verified_at = None
        user.save()

        if settings.EMAIL_VERIFICATION_REQUIRED:
            apply_email_verification_restriction(user)
            try:
                send_verification_email(user)
            except Exception as email_error:
                logger.error("Failed to send verification email after email change for %s: %s", user.email, email_error)

        logger.info(f"User {user.id} changed email from {current_email} to {new_email}")
        return Response({
            'success': True,
            'message': 'Email updated successfully. Please verify your new email.' if settings.EMAIL_VERIFICATION_REQUIRED else 'Email updated successfully',
            'email': new_email,
            'email_verification_required': settings.EMAIL_VERIFICATION_REQUIRED,
            'email_verified': user.email_verified,
        })

    @action(detail=False, methods=['post'])
    def change_password(self, request):
        """Change user's password (requires current email and password)"""
        current_email = request.data.get('current_email')
        current_password = request.data.get('current_password')
        new_password = request.data.get('new_password')
        confirm_password = request.data.get('confirm_password')

        if not current_email or not current_password or not new_password or not confirm_password:
            return Response({
                'error': 'Current email, current password, new password, and confirm password are required'
            }, status=400)

        # Find user by email
        try:
            user = User.objects.get(email=current_email)
        except User.DoesNotExist:
            return Response({'error': 'Invalid credentials'}, status=400)

        # Verify current password
        if not user.check_password(current_password):
            return Response({'current_password': ['Current password is incorrect.']}, status=400)

        # Check new password matches confirmation
        if new_password != confirm_password:
            return Response({'confirm_password': ['New passwords do not match.']}, status=400)

        # Check password length
        if len(new_password) < 8:
            return Response({'new_password': ['Password must be at least 8 characters long.']}, status=400)

        # Check new password is different from current
        if current_password == new_password:
            return Response({'new_password': ['New password must be different from current password.']}, status=400)

        # Set new password
        user.set_password(new_password)
        user.save()

        logger.info(f"User {user.id} changed password")
        return Response({
            'success': True,
            'message': 'Password updated successfully'
        })


class PromptTemplateViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PromptTemplateSerializer
    permission_classes = [permissions.AllowAny]
    queryset = PromptTemplate.objects.filter(is_active=True).order_by('order', 'text')


class UserProfilePromptViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = UserProfilePromptSerializer
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        queryset = UserProfilePrompt.objects.filter(is_active=True).select_related('template', 'user').prefetch_related('poll_votes__voter')
        user_id = self.request.query_params.get('user_id')
        if user_id:
            queryset = queryset.filter(user_id=user_id)
        return queryset.order_by('order', 'created_at')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        viewer_id = self.request.query_params.get('viewer_id') or self.request.data.get('viewer_id')
        owner_id = self.request.query_params.get('owner_id') or self.request.query_params.get('user_id')
        include_votes = self.request.query_params.get('include_votes', 'false').lower() == 'true'
        if viewer_id:
            context['viewer_id'] = viewer_id
        if owner_id:
            context['owner_id'] = owner_id
        context['include_poll_votes'] = include_votes
        return context

    def _validate_prompt_payloads(self, prompt_payloads):
        if not isinstance(prompt_payloads, list):
            return 'Prompts must be provided as a list.'
        if len(prompt_payloads) > UserProfilePrompt.MAX_PER_USER:
            return 'You can add up to 6 prompts: 3 written, 1 voice, 1 video, and 1 poll.'

        type_counts = defaultdict(int)
        normalized = []
        text_fields = {}
        template_ids = set()

        for index, item in enumerate(prompt_payloads):
            if not isinstance(item, dict):
                return 'Each prompt must be an object.'

            template_id = item.get('template_id') or item.get('template')
            prompt_type = item.get('prompt_type')
            if not template_id or prompt_type not in {'written', 'voice', 'video', 'poll'}:
                return 'Each prompt needs a template_id and valid prompt_type.'
            if not PromptTemplate.objects.filter(id=template_id, is_active=True).exists():
                return 'One or more selected prompts are not available.'
            if str(template_id) in template_ids:
                return 'Each selected prompt must be unique.'
            template_ids.add(str(template_id))

            type_counts[prompt_type] += 1
            if prompt_type == 'written' and type_counts[prompt_type] > UserProfilePrompt.MAX_WRITTEN_PER_USER:
                return 'You can use at most 3 written prompts.'
            if prompt_type in {'voice', 'video', 'poll'} and type_counts[prompt_type] > 1:
                return 'You can use at most one voice prompt, one video prompt, and one poll prompt.'

            written_answer = (item.get('written_answer') or '').strip()
            media_url = (item.get('media_url') or '').strip()
            poll_options = item.get('poll_options') or []
            duration = item.get('media_duration_seconds')

            if prompt_type == 'written':
                if not written_answer:
                    return 'Written prompts need an answer.'
                if len(written_answer) > UserProfilePrompt.MAX_WRITTEN_CHARS:
                    return 'Written prompt answers must be 150 characters or fewer.'
                text_fields[f'written_prompt_{index}'] = written_answer
                media_url = ''
                duration = None
                poll_options = []
            elif prompt_type in {'voice', 'video'}:
                if not media_url:
                    return 'Voice and video prompts need uploaded media.'
                try:
                    duration_value = float(duration)
                except (TypeError, ValueError):
                    return 'Voice and video prompts need a valid duration.'
                if duration_value <= 0 or duration_value > UserProfilePrompt.MAX_MEDIA_SECONDS:
                    return 'Voice and video prompts must be 30 seconds or shorter.'
                written_answer = ''
                poll_options = []
                duration = round(duration_value, 2)
            else:
                if not isinstance(poll_options, list) or len(poll_options) != UserProfilePrompt.POLL_OPTION_COUNT:
                    return 'Poll prompts need exactly 3 options.'
                cleaned_options = []
                for option_index, option in enumerate(poll_options):
                    option_text = str(option).strip()
                    if not option_text:
                        return 'Poll options cannot be empty.'
                    if len(option_text) > 80:
                        return 'Poll options must be 80 characters or fewer.'
                    cleaned_options.append(option_text)
                    text_fields[f'poll_option_{index}_{option_index}'] = option_text
                written_answer = ''
                media_url = ''
                duration = None
                poll_options = cleaned_options

            normalized.append({
                'template_id': template_id,
                'prompt_type': prompt_type,
                'order': index,
                'written_answer': written_answer,
                'media_url': media_url,
                'media_duration_seconds': duration,
                'poll_options': poll_options,
                'is_active': True,
            })

        from api.utils.word_filter import validate_text_fields
        has_restricted, found_words = validate_text_fields(**text_fields)
        if has_restricted:
            return f'Your prompts contain restricted words: {", ".join(found_words)}'

        return normalized

    @action(detail=False, methods=['post'], url_path='replace-set')
    def replace_set(self, request):
        user_id = request.data.get('user_id')
        if not user_id:
            return Response({'error': 'user_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        editor_id = request.data.get('editor_id') or request.data.get('viewer_id')
        if editor_id and str(editor_id) != str(user_id):
            return Response({'error': 'You can only edit your own profile prompts.'}, status=status.HTTP_403_FORBIDDEN)
        if getattr(request.user, 'is_authenticated', False) and str(request.user.id) != str(user_id):
            return Response({'error': 'You can only edit your own profile prompts.'}, status=status.HTTP_403_FORBIDDEN)

        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        normalized_or_error = self._validate_prompt_payloads(request.data.get('prompts'))
        if isinstance(normalized_or_error, str):
            return Response({'error': normalized_or_error}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            UserProfilePrompt.objects.filter(user=user).delete()
            created = [
                UserProfilePrompt.objects.create(user=user, **prompt_data)
                for prompt_data in normalized_or_error
            ]

        serializer = self.get_serializer(created, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _required_like_gate_error(self, voter, owner):
        if not getattr(owner, 'require_answers_for_likes', False):
            return None
        required_qids = set(
            UserRequiredQuestion.objects.filter(
                user=owner, question__is_disabled=False,
            ).values_list('question_id', flat=True)
        )
        if not required_qids:
            return None
        answered_qids = set(
            UserAnswer.objects.filter(
                user=voter, question_id__in=required_qids
            ).values_list('question_id', flat=True)
        )
        if required_qids.issubset(answered_qids):
            return None
        return "You must answer all of this user's required questions before you can like them."

    @action(detail=True, methods=['post'], url_path='vote')
    def vote(self, request, pk=None):
        prompt = self.get_object()
        if prompt.prompt_type != 'poll':
            return Response({'error': 'Only poll prompts can be voted on.'}, status=status.HTTP_400_BAD_REQUEST)

        voter_id = request.data.get('voter_id')
        if not voter_id:
            return Response({'error': 'voter_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            voter = User.objects.get(id=voter_id)
        except User.DoesNotExist:
            return Response({'error': 'Voter not found'}, status=status.HTTP_404_NOT_FOUND)

        try:
            selected_index = int(request.data.get('selected_option_index'))
        except (TypeError, ValueError):
            return Response({'error': 'selected_option_index is required'}, status=status.HTTP_400_BAD_REQUEST)

        options = prompt.poll_options or []
        if selected_index < 0 or selected_index >= len(options):
            return Response({'error': 'selected_option_index is invalid'}, status=status.HTTP_400_BAD_REQUEST)

        comment = (request.data.get('comment') or '').strip()
        if len(comment) > UserProfilePrompt.MAX_POLL_COMMENT_CHARS:
            return Response({'error': 'Poll comments must be 200 characters or fewer.'}, status=status.HTTP_400_BAD_REQUEST)

        from api.utils.word_filter import validate_text_fields
        has_restricted, found_words = validate_text_fields(prompt_poll_comment=comment)
        if has_restricted:
            return Response(
                {'error': f'Your comment contains restricted words: {", ".join(found_words)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            vote, _ = PromptPollVote.objects.update_or_create(
                prompt=prompt,
                voter=voter,
                defaults={
                    'selected_option_index': selected_index,
                    'comment': comment,
                },
            )

            is_self_vote = str(voter.id) == str(prompt.user_id)

            if not is_self_vote:
                user_result, like_created = UserResult.objects.get_or_create(
                    user=voter,
                    result_user=prompt.user,
                    tag='like',
                )

                if like_created:
                    Notification.objects.create(
                        recipient=prompt.user,
                        sender=voter,
                        notification_type='like',
                        related_user_result=user_result,
                    )

                    mutual_like = UserResult.objects.filter(
                        user=prompt.user,
                        result_user=voter,
                        tag='like',
                    ).exists()
                    if mutual_like:
                        Notification.objects.create(
                            recipient=voter,
                            sender=prompt.user,
                            notification_type='match',
                            related_user_result=user_result,
                        )
                        Notification.objects.create(
                            recipient=prompt.user,
                            sender=voter,
                            notification_type='match',
                            related_user_result=user_result,
                        )

            option_text = options[selected_index] if selected_index < len(options) else ''
            note = f'Voted for "{option_text}"'
            if comment:
                note = f'{note}: {comment}'

            if not is_self_vote:
                Notification.objects.create(
                    recipient=prompt.user,
                    sender=voter,
                    notification_type='prompt_poll',
                    note=note,
                    related_prompt_poll_vote=vote,
                )

            if comment and not is_self_vote:
                if str(voter.id) < str(prompt.user_id):
                    p1_id, p2_id = voter.id, prompt.user_id
                else:
                    p1_id, p2_id = prompt.user_id, voter.id

                conversation, _ = Conversation.objects.get_or_create(
                    participant1_id=p1_id,
                    participant2_id=p2_id,
                )
                Message.objects.create(
                    conversation=conversation,
                    sender=voter,
                    receiver=prompt.user,
                    content=comment,
                )

        return Response(PromptPollVoteSerializer(vote).data, status=status.HTTP_200_OK)


class TagViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TagSerializer
    permission_classes = [permissions.IsAuthenticated]
    queryset = Tag.objects.all()


class RestrictedWordViewSet(viewsets.ModelViewSet):
    """Dashboard CRUD for the words used by the content filter."""

    serializer_class = RestrictedWordSerializer
    permission_classes = [permissions.AllowAny]
    queryset = RestrictedWord.objects.all()
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['word']
    ordering_fields = ['word', 'severity', 'is_active', 'created_at', 'updated_at']
    ordering = ['word']

    def _get_admin_user(self, request):
        user_id = request.query_params.get('user_id')
        if not user_id:
            try:
                user_id = (request.data or {}).get('user_id')
            except Exception:
                user_id = None
        if not user_id:
            return None
        return User.objects.filter(
            id=user_id,
            is_active=True,
        ).filter(Q(is_admin=True) | Q(is_staff=True)).first()

    def _require_admin(self, request):
        if not self._get_admin_user(request):
            return Response({'error': 'Admin only'}, status=status.HTTP_403_FORBIDDEN)
        return None

    def list(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        return denied or super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        return denied or super().retrieve(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        if denied:
            return denied
        response = super().create(request, *args, **kwargs)
        clear_restricted_words_cache()
        return response

    def update(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        if denied:
            return denied
        response = super().update(request, *args, **kwargs)
        clear_restricted_words_cache()
        return response

    def partial_update(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        if denied:
            return denied
        response = super().partial_update(request, *args, **kwargs)
        clear_restricted_words_cache()
        return response

    def destroy(self, request, *args, **kwargs):
        denied = self._require_admin(request)
        if denied:
            return denied
        response = super().destroy(request, *args, **kwargs)
        clear_restricted_words_cache()
        return response


class QuestionViewSet(viewsets.ModelViewSet):
    serializer_class = QuestionSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['text']
    ordering_fields = ['created_at', 'question_number']
    ordering = ['question_number', 'group_number']

    def get_queryset(self):
        # Use prefetch_related to optimize queries for tags and related objects
        queryset = Question.objects.all().prefetch_related('tags', 'answers').select_related('submitted_by')
        
        # For retrieve action, conditionally prefetch user_answers only if needed
        if self.action == 'retrieve':
            skip_user_answers = self.request.query_params.get('skip_user_answers', 'false').lower() == 'true'
            if not skip_user_answers:
                # Only prefetch user_answers if we're actually going to serialize them
                queryset = queryset.prefetch_related(Prefetch(
                    'user_answers',
                    queryset=UserAnswer.objects.filter(user__is_disabled=False).select_related('user', 'question'),
                ))

        # Filter by is_approved=True by default (hide unapproved questions from public)
        # Allow override via query param for admin endpoints
        # Also allow update/partial_update actions to access unapproved questions
        include_unapproved = (
            self.request.query_params.get('include_unapproved', 'false').lower() == 'true' or
            self.action in ['update', 'partial_update', 'destroy']
        )
        if not include_unapproved:
            queryset = queryset.filter(is_approved=True)

        include_disabled = (
            self.request.query_params.get('include_disabled', 'false').lower() == 'true' or
            self.action in ['update', 'partial_update', 'destroy']
        )
        if not include_disabled:
            queryset = queryset.filter(is_disabled=False)

        # Filter by is_mandatory if specified
        is_mandatory = self.request.query_params.get('is_mandatory')
        if is_mandatory is not None:
            queryset = queryset.filter(is_mandatory=is_mandatory.lower() == 'true')

        # Filter by is_required_for_match if specified
        is_required = self.request.query_params.get('is_required_for_match')
        if is_required is not None:
            queryset = queryset.filter(is_required_for_match=is_required.lower() == 'true')

        # Filter by submitted_by if specified
        submitted_by = self.request.query_params.get('submitted_by')
        if submitted_by:
            queryset = queryset.filter(submitted_by__id=submitted_by)

        # Filter by question_number if specified (supports multiple values and gt/lt)
        question_numbers = self.request.query_params.getlist('question_number')
        if question_numbers:
            queryset = queryset.filter(question_number__in=question_numbers)

        # Support question_number__gt for pagination
        question_number_gt = self.request.query_params.get('question_number__gt')
        if question_number_gt:
            queryset = queryset.filter(question_number__gt=int(question_number_gt))

        # Filter by tags if specified
        tags = self.request.query_params.getlist('tags')
        if tags:
            queryset = queryset.filter(tags__name__in=tags).distinct()

        # Filter by whether user has answered (requires authenticated user)
        has_answer = self.request.query_params.get('has_answer')
        if has_answer is not None and self.request.user.is_authenticated:
            if has_answer.lower() == 'true':
                queryset = queryset.filter(user_answers__user=self.request.user).distinct()
            else:
                queryset = queryset.exclude(user_answers__user=self.request.user)

        logger.info(f"QuestionViewSet.get_queryset() called. Request: {self.request.method} {self.request.path}")
        logger.info(f"Query params: {self.request.query_params}")
        logger.info(f"Returning {queryset.count()} questions")

        return queryset

    def get_serializer_class(self):
        if self.action == 'retrieve':
            # For edit operations, skip user_answers to improve performance
            skip_user_answers = self.request.query_params.get('skip_user_answers', 'false').lower() == 'true'
            if skip_user_answers:
                return QuestionSerializer
            return DetailedQuestionSerializer
        return QuestionSerializer
    
    def get_serializer_context(self):
        """Ensure request context is passed to serializer"""
        context = super().get_serializer_context()
        context['request'] = self.request
        # DetailedQuestionSerializer nests UserAnswerSerializer via user_answers.
        viewer, _ = _resolve_viewer(self.request)
        context['note_visible_author_ids'] = NoteVisibilityResolver(viewer)
        return context

    def create(self, request, *args, **kwargs):
        """
        Custom create method to handle tag creation and validation
        """
        try:
            # Extract data from request
            text = request.data.get('text', '').strip()
            user_id = request.data.get('user_id')  # Get user_id from frontend
            question_name = request.data.get('question_name', '').strip()
            # question_number is NOT accepted from client - assigned only on approval
            group_number = request.data.get('group_number')
            group_name = request.data.get('group_name', '').strip()
            group_name_text = request.data.get('group_name_text', '').strip()
            question_type = request.data.get('question_type', 'basic')
            tags = request.data.get('tags', [])
            is_required_for_match = request.data.get('is_required_for_match', False)
            is_mandatory = request.data.get('is_mandatory', False)
            is_approved = request.data.get('is_approved', False)  # User-submitted questions need approval
            skip_me = request.data.get('skip_me', False)
            skip_looking_for = request.data.get('skip_looking_for', False)
            open_to_all_me = request.data.get('open_to_all_me', False)
            open_to_all_looking_for = request.data.get('open_to_all_looking_for', True)
            is_group = request.data.get('is_group', False)
            value_label_1 = request.data.get('value_label_1', '').strip()
            value_label_5 = request.data.get('value_label_5', '').strip()
            
            # Validate required fields
            if not text:
                return Response({
                    'error': 'Question text is required'
                }, status=status.HTTP_400_BAD_REQUEST)

            if len(text) > 100:  # Updated to match frontend limit
                return Response({
                    'error': 'Question text must be less than 100 characters'
                }, status=status.HTTP_400_BAD_REQUEST)

            # Validate for restricted words
            from api.utils.word_filter import validate_text_fields

            has_restricted, found_words = validate_text_fields(
                text=text,
                question_name=question_name
            )

            if has_restricted:
                # Auto-restrict the submitting user for TOS violation
                if user_id:
                    try:
                        from django.contrib.auth import get_user_model
                        RestrictUser = get_user_model()
                        submitter = RestrictUser.objects.get(id=user_id)
                        submitter.is_banned = True
                        submitter.ban_reason = f'Restricted words in question: {", ".join(found_words)}'
                        submitter.ban_date = timezone.now()
                        submitter.save(update_fields=['is_banned', 'ban_reason', 'ban_date'])
                    except RestrictUser.DoesNotExist:
                        pass
                return Response({
                    'error': f'Your question contains restricted words: {", ".join(found_words)}',
                    'is_banned': True
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not tags:
                return Response({
                    'error': 'At least one tag is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if len(tags) > 3:
                return Response({
                    'error': 'Maximum 3 tags allowed'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not value_label_1:
                return Response({
                    'error': 'Value label 1 is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not value_label_5:
                return Response({
                    'error': 'Value label 5 is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Get the user object if user_id is provided
            submitted_by_user = None
            if user_id:
                try:
                    from django.contrib.auth import get_user_model
                    User = get_user_model()
                    submitted_by_user = User.objects.get(id=user_id)
                    logger.info(f"Found user for question submission: {submitted_by_user.username}")
                except User.DoesNotExist:
                    logger.warning(f"User ID {user_id} not found, question will have no submitter")
            elif request.user.is_authenticated:
                submitted_by_user = request.user
            
            # Create the question
            # question_number is always None on create - assigned only on approval
            question_data = {
                'text': text,
                'question_name': question_name or text[:50],  # Use text as name if not provided
                'question_number': None,  # Always None on create - assigned only on approval
                'group_number': group_number,
                'group_name': group_name,
                'group_name_text': group_name_text,
                'question_type': question_type,
                'is_required_for_match': is_required_for_match,
                'is_mandatory': is_mandatory,
                # submitted_by is NOT set here: it is read_only on QuestionSerializer, so DRF
                # strips it from input data and the question would be saved with no submitter.
                # It goes through serializer.save() below instead.
                'is_approved': is_approved,
                'skip_me': skip_me,
                'skip_looking_for': skip_looking_for,
                'open_to_all_me': open_to_all_me,
                'open_to_all_looking_for': open_to_all_looking_for,
                'is_group': is_group,
            }
            
            # If question is being created as approved, assign number atomically
            if is_approved:
                from .models import QuestionNumberCounter
                question_data['question_number'] = QuestionNumberCounter.allocate_next_number()
            
            serializer = self.get_serializer(data=question_data)
            serializer.is_valid(raise_exception=True)
            # Passed to save() rather than through the input data: `submitted_by` is a
            # read_only serializer field, and read_only fields are dropped from validated_data.
            # Every question created before this landed has submitted_by = NULL as a result,
            # which is why the "Submitted" filter never matched anything.
            question = serializer.save(submitted_by=submitted_by_user)
            
            # Invalidate metadata cache if question is approved (so it appears in questions list immediately)
            if question.is_approved:
                from django.core.cache import cache
                cache_key = 'questions_metadata_v2'
                cache_deleted = cache.delete(cache_key)
                logger.info(f"Question created and approved: {question.id}, question_number: {question.question_number}, cache invalidated (deleted: {cache_deleted})")
            
            # Add tags
            for tag_name in tags:
                tag, created = Tag.objects.get_or_create(name=tag_name.lower())
                question.tags.add(tag)
                if created:
                    logger.info(f"Created new tag: {tag_name}")
                else:
                    logger.info(f"Added existing tag: {tag_name}")
            
            # Create answers for positions 1 and 5, with empty answers for positions 2, 3, 4
            from .models import QuestionAnswer
            
            # Create all 5 answer options
            answer_values = [
                {'value': '1', 'answer_text': value_label_1, 'order': 0},
                {'value': '2', 'answer_text': '', 'order': 1},
                {'value': '3', 'answer_text': '', 'order': 2},
                {'value': '4', 'answer_text': '', 'order': 3},
                {'value': '5', 'answer_text': value_label_5, 'order': 4},
            ]
            
            for answer_data in answer_values:
                QuestionAnswer.objects.create(
                    question=question,
                    value=answer_data['value'],
                    answer_text=answer_data['answer_text'],
                    order=answer_data['order']
                )
            
            logger.info(f"Question created successfully: {question.id}")
            
            # Return the created question
            return Response(serializer.data, status=status.HTTP_201_CREATED)
            
        except Exception as e:
            logger.error(f"Error creating question: {e}")
            return Response({
                'error': 'Failed to create question'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def update(self, request, *args, **kwargs):
        """
        Custom update method to handle tag updates and validation
        """
        try:
            question = self.get_object()
            
            # Check if this is a PATCH request with only is_approved field (simple toggle)
            if request.method == 'PATCH' and 'is_approved' in request.data and len(request.data) == 1:
                from django.core.cache import cache
                from .models import QuestionNumberCounter
                old_approved_status = question.is_approved
                new_approved_status = request.data.get('is_approved')
                
                # If transitioning to approved and question_number is NULL, assign it atomically
                if new_approved_status and not old_approved_status and question.question_number is None:
                    question.question_number = QuestionNumberCounter.allocate_next_number()
                elif not new_approved_status and old_approved_status:
                    # If unapproving, set question_number to NULL
                    question.question_number = None
                
                question.is_approved = new_approved_status
                update_fields = ['is_approved']
                if question.question_number is None or (new_approved_status and not old_approved_status):
                    update_fields.append('question_number')
                question.save(update_fields=update_fields)
                
                # Invalidate metadata cache if approval status actually changed
                if old_approved_status != question.is_approved:
                    cache.delete('questions_metadata_v2')
                    logger.info(f"Question approval toggled via PATCH: {question.id}, is_approved={question.is_approved}, question_number={question.question_number}, cache invalidated")
                else:
                    logger.info(f"Question approval unchanged via PATCH: {question.id}, is_approved={question.is_approved}")
                
                serializer = self.get_serializer(question)
                return Response(serializer.data)
            
            # Extract data from request
            text = request.data.get('text', '').strip()
            question_name = request.data.get('question_name', '').strip()
            # question_number is NOT accepted from client - assigned only on approval
            group_number = request.data.get('group_number')
            group_name = request.data.get('group_name', '').strip()
            group_name_text = request.data.get('group_name_text', '').strip()
            question_type = request.data.get('question_type', 'basic')
            tags = request.data.get('tags', [])
            question_type = request.data.get('question_type', question.question_type)
            is_required_for_match = request.data.get('is_required_for_match', question.is_required_for_match)
            is_approved = request.data.get('is_approved', question.is_approved)
            skip_me = request.data.get('skip_me', question.skip_me)
            skip_looking_for = request.data.get('skip_looking_for', question.skip_looking_for)
            open_to_all_me = request.data.get('open_to_all_me', question.open_to_all_me)
            open_to_all_looking_for = request.data.get('open_to_all_looking_for', question.open_to_all_looking_for)
            is_group = request.data.get('is_group', question.is_group)
            answers = request.data.get('answers', [])
            
            # Validate required fields (skip for PATCH with only is_approved)
            if not text:
                return Response({
                    'error': 'Question text is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if len(text) > 1000:
                return Response({
                    'error': 'Question text must be less than 1000 characters'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not tags:
                return Response({
                    'error': 'At least one tag is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Update the question
            # question_number is NOT updated from client - only assigned on approval transition
            question_data = {
                'text': text,
                'question_name': question_name,
                # question_number is NOT updated from client - preserve existing or assign on approval
                'group_number': group_number,
                'group_name': group_name,
                'group_name_text': group_name_text,
                'question_type': question_type,
                'question_type': question_type,
                'is_required_for_match': is_required_for_match,
                'is_approved': is_approved,
                'skip_me': skip_me,
                'skip_looking_for': skip_looking_for,
                'open_to_all_me': open_to_all_me,
                'open_to_all_looking_for': open_to_all_looking_for,
                'is_group': is_group,
            }
            
            # Check if approval status is changing
            from django.core.cache import cache
            from .models import QuestionNumberCounter
            old_approved_status = question.is_approved
            
            # If transitioning to approved and question_number is NULL, assign it atomically
            if is_approved and not old_approved_status and question.question_number is None:
                question_data['question_number'] = QuestionNumberCounter.allocate_next_number()
            elif not is_approved and old_approved_status:
                # If unapproving, set question_number to NULL
                question_data['question_number'] = None
            else:
                # Preserve existing question_number
                question_data['question_number'] = question.question_number
            
            serializer = self.get_serializer(question, data=question_data, partial=True)
            serializer.is_valid(raise_exception=True)
            updated_question = serializer.save()
            
            # Invalidate metadata cache if approval status changed
            if old_approved_status != updated_question.is_approved:
                cache.delete('questions_metadata_v2')
                logger.info(f"Question approval changed during update: {updated_question.id}, is_approved={updated_question.is_approved}, cache invalidated")
            
            # Clear existing tags and add new ones
            updated_question.tags.clear()
            for tag_name in tags:
                tag, created = Tag.objects.get_or_create(name=tag_name.lower())
                updated_question.tags.add(tag)
                if created:
                    logger.info(f"Created new tag: {tag_name}")
                else:
                    logger.info(f"Added existing tag: {tag_name}")
            
            # Update answers if provided
            if answers:
                from .models import QuestionAnswer
                # Clear existing answers
                QuestionAnswer.objects.filter(question=updated_question).delete()
                # Create new answers
                for i, answer_data in enumerate(answers):
                    if answer_data.get('value'):
                        QuestionAnswer.objects.create(
                            question=updated_question,
                            value=answer_data['value'],
                            answer_text=answer_data['answer'],
                            order=i
                        )
            
            logger.info(f"Question updated successfully: {updated_question.id}")
            
            # Return the updated question
            return Response(serializer.data)
            
        except Exception as e:
            logger.error(f"Error updating question: {e}")
            return Response({
                'error': 'Failed to update question'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a question (admin only)"""
        from django.core.cache import cache
        from .models import QuestionNumberCounter
        try:
            question = Question.objects.get(pk=pk)
            
            # Assign question_number atomically if not already assigned
            if question.question_number is None:
                question.question_number = QuestionNumberCounter.allocate_next_number()
            
            question.is_approved = True
            question.save(update_fields=['is_approved', 'question_number'])

            # Invalidate metadata cache when approval status changes
            cache_key = 'questions_metadata_v2'
            cache_deleted = cache.delete(cache_key)
            logger.info(f"Question approved: {question.id}, question_number: {question.question_number}, cache invalidated (deleted: {cache_deleted})")

            serializer = self.get_serializer(question)
            return Response(serializer.data)
        except Question.DoesNotExist:
            return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error approving question: {e}")
            return Response({
                'error': 'Failed to approve question'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Reject a question (admin only)"""
        from django.core.cache import cache
        try:
            question = Question.objects.get(pk=pk)
            question.is_approved = False
            # Set question_number to NULL when unapproving
            question.question_number = None
            question.save(update_fields=['is_approved', 'question_number'])

            # Invalidate metadata cache when approval status changes
            cache.delete('questions_metadata_v2')
            logger.info(f"Question rejected: {question.id}, question_number set to NULL, cache invalidated")

            serializer = self.get_serializer(question)
            return Response(serializer.data)
        except Question.DoesNotExist:
            return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error rejecting question: {e}")
            return Response({
                'error': 'Failed to reject question'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['patch', 'post'])
    def toggle_approval(self, request, pk=None):
        """Toggle question approval status"""
        from django.core.cache import cache
        from .models import QuestionNumberCounter
        try:
            question = Question.objects.get(pk=pk)
            old_approved = question.is_approved
            new_approved = not old_approved
            
            # If transitioning to approved and question_number is NULL, assign it atomically
            if new_approved and question.question_number is None:
                question.question_number = QuestionNumberCounter.allocate_next_number()
            elif not new_approved:
                # If unapproving, set question_number to NULL
                question.question_number = None
            
            question.is_approved = new_approved
            question.save(update_fields=['is_approved', 'question_number'])

            # Invalidate metadata cache when approval status changes
            cache.delete('questions_metadata_v2')
            logger.info(f"Question approval toggled: {question.id}, is_approved={question.is_approved}, question_number={question.question_number}, cache invalidated")

            serializer = self.get_serializer(question)
            return Response(serializer.data)
        except Question.DoesNotExist:
            return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error toggling approval: {e}", exc_info=True)
            return Response({
                'error': f'Failed to toggle approval: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'])
    def mandatory(self, request):
        """Get mandatory questions"""
        questions = self.get_queryset().filter(question_type='mandatory')
        serializer = self.get_serializer(questions, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def unanswered(self, request):
        """Get questions user hasn't answered"""
        if request.user.is_authenticated:
            answered_question_ids = request.user.answers.values_list('question_id', flat=True)
            questions = self.get_queryset().exclude(id__in=answered_question_ids)
        else:
            # If not authenticated, return all questions
            questions = self.get_queryset()
        serializer = self.get_serializer(questions, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def restricted_text(self, request):
        """Get restricted text questions (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)

        # Get questions related to restricted text
        restricted_questions = Question.objects.filter(
            question_type='restricted_text'
        )
        serializer = self.get_serializer(restricted_questions, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def metadata(self, request):
        """
        Get question metadata in a single optimized query.
        Returns: distinct question numbers, total count, and answer counts.
        This replaces multiple paginated requests on the frontend.
        """
        from django.core.cache import cache
        from django.db.models import Count

        # Check if client wants to bypass cache (for immediate refresh after approval)
        bypass_cache = request.query_params.get('bypass_cache', 'false').lower() == 'true'
        
        # Try to get from cache first (5 minute TTL) - unless bypass is requested
        cache_key = 'questions_metadata_v2'  # Changed version to force cache refresh
        cached_data = None if bypass_cache else cache.get(cache_key)

        if cached_data and 'gender_answer_count' in cached_data:
            logger.info(f"Returning cached question metadata (bypass_cache={bypass_cache})")
            # Log what question numbers are in cache for debugging
            cached_question_numbers = cached_data.get('distinct_question_numbers', [])
            logger.info(f"Cached metadata contains {len(cached_question_numbers)} question numbers")
            logger.info(f"Has question 18 in cache? {18 in cached_question_numbers}")
            return Response(cached_data)
        
        if bypass_cache:
            logger.info("Bypassing cache for metadata request (fresh data requested)")

        # Get distinct question numbers using database aggregation (fast with index)
        # Only include approved questions
        distinct_numbers = Question.objects.filter(
            is_approved=True, is_disabled=False,
        ).values('question_number').distinct().order_by('question_number')
        question_numbers = [item['question_number'] for item in distinct_numbers]
        
        # Debug logging
        logger.info(f"Fresh metadata query: Found {len(question_numbers)} distinct approved question numbers")
        logger.info(f"Question numbers: {question_numbers}")
        logger.info(f"Has question 18? {18 in question_numbers}")
        # Check if question 18 exists and is approved
        q18_exists = Question.objects.filter(question_number=18).exists()
        q18_approved = Question.objects.filter(question_number=18, is_approved=True).exists()
        logger.info(f"Question 18 exists: {q18_exists}, is_approved: {q18_approved}")

        # Calculate answer counts efficiently using aggregation
        answer_counts = {}

        # Group questions by question_number (only approved questions)
        questions_by_number = {}
        questions = Question.objects.filter(is_approved=True, is_disabled=False).prefetch_related('user_answers')

        for question in questions:
            if question.question_number not in questions_by_number:
                questions_by_number[question.question_number] = []
            questions_by_number[question.question_number].append(question)

        # Calculate counts per question group
        for question_number, question_group in questions_by_number.items():
            if not question_group:
                continue

            # Check if grouped question
            is_grouped = len(question_group) > 1 or question_group[0].question_type in ['grouped', 'four', 'triple', 'double']

            if is_grouped:
                # For grouped: count unique users who answered ANY question in group
                # Uses the prefetched user_answers cache from line above instead of a fresh query per question
                user_ids = set()
                for question in question_group:
                    user_ids.update(ua.user_id for ua in question.user_answers.all())
                answer_counts[question_number] = len(user_ids)
            else:
                # For individual: count users who answered this specific question
                user_ids = {ua.user_id for ua in question_group[0].user_answers.all()}
                answer_counts[question_number] = len(user_ids)

        # Prepare response data
        metadata = {
            'distinct_question_numbers': question_numbers,
            'mandatory_question_numbers': [
                number for number in question_numbers
                if number is not None and any(question.is_mandatory for question in questions_by_number.get(number, ()))
            ],
            'total_question_groups': len(question_numbers),
            'gender_answer_count': UserAnswer.objects.filter(question__question_number__in=[mq.MALE, mq.FEMALE]).values('user_id').distinct().count(),
            'answer_counts': answer_counts
        }

        # Cache for 1 minute (60 seconds) - faster updates while still maintaining performance
        cache.set(cache_key, metadata, 60)

        logger.info(f"Generated question metadata: {len(question_numbers)} question groups")
        return Response(metadata)

    @action(detail=False, methods=['get'])
    def answer_counts(self, request):
        """Get answer counts for questions"""
        # Get all questions grouped by question_number
        questions = Question.objects.filter(is_disabled=False).order_by('question_number', 'group_number')

        # Create a dictionary to store answer counts by question_number
        answer_counts = {}

        # Group questions by question_number
        questions_by_number = {}
        for question in questions:
            if question.question_number not in questions_by_number:
                questions_by_number[question.question_number] = []
            questions_by_number[question.question_number].append(question)

        # Calculate answer counts for each question group
        for question_number, question_group in questions_by_number.items():
            if not question_group:
                continue

            # Check if this is a grouped question (multiple questions with same question_number)
            is_grouped = len(question_group) > 1 or question_group[0].question_type in ['grouped', 'four', 'triple', 'double']

            if is_grouped:
                # For grouped questions: count users who answered ANY question in the group
                user_ids_with_answers = set()
                for question in question_group:
                    question_user_ids = UserAnswer.objects.filter(question=question).values_list('user_id', flat=True)
                    user_ids_with_answers.update(question_user_ids)
                answer_counts[question_number] = len(user_ids_with_answers)
            else:
                # For individual questions: count users who answered this specific question
                question = question_group[0]
                count = UserAnswer.objects.filter(question=question).values('user').distinct().count()
                answer_counts[question_number] = count

        return Response(answer_counts)


class UserAnswerViewSet(viewsets.ModelViewSet):
    serializer_class = UserAnswerSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    @staticmethod
    def _as_bool(value):
        if isinstance(value, str):
            return value.lower() in ('true', '1', 'yes', 'on')
        return bool(value)

    @staticmethod
    def _sync_required_question(user, question, required_value=None, required_present=False):
        if question.is_mandatory:
            UserRequiredQuestion.objects.get_or_create(user=user, question=question)
        elif required_present:
            if UserAnswerViewSet._as_bool(required_value):
                UserRequiredQuestion.objects.get_or_create(user=user, question=question)
            else:
                UserRequiredQuestion.objects.filter(user=user, question=question).delete()

    ME_NOTE_MAX_LENGTH = 160

    @staticmethod
    def _clean_me_note(raw_value):
        """Normalize and validate a me_note payload value.

        Returns (note_text, error_response_or_None). Rejects with a 400 like feed
        posts do rather than banning the user the way identity fields (bio, username)
        do -- an answer note is ephemeral content, not an identity claim.
        """
        note = (raw_value or '')
        if not isinstance(note, str):
            return None, Response({'error': 'Note must be text.'}, status=status.HTTP_400_BAD_REQUEST)
        note = note.strip()
        if len(note) > UserAnswerViewSet.ME_NOTE_MAX_LENGTH:
            return None, Response(
                {'error': f'Note too long (max {UserAnswerViewSet.ME_NOTE_MAX_LENGTH} chars).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if note:
            from api.utils.word_filter import validate_text_fields
            has_restricted, found_words = validate_text_fields(answer_note=note)
            if has_restricted:
                return None, Response(
                    {'error': f'Note contains restricted words: {", ".join(found_words)}'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return note, None

    @staticmethod
    def _sync_answered_count(user):
        actual_count = UserAnswer.objects.filter(user=user).count()
        if actual_count != user.questions_answered_count:
            User.objects.filter(id=user.id).update(questions_answered_count=actual_count)
            user.questions_answered_count = actual_count
        return actual_count

    def get_queryset(self):
        queryset = UserAnswer.objects.filter(question__is_disabled=False, user__is_disabled=False).select_related(
            'question', 'user', 'question__submitted_by'
        ).prefetch_related(
            'question__tags', 'question__answers'
        )

        # Filter by user if user parameter is provided
        user_id = self.request.query_params.get('user')
        if user_id:
            queryset = queryset.filter(user_id=user_id)

        # Filter by question_number so the detail page can fetch only relevant answers
        question_number = self.request.query_params.get('question_number')
        if question_number:
            queryset = queryset.filter(question__question_number=question_number)

        return queryset

    def get_serializer_context(self):
        """Wire note visibility so UserAnswerSerializer can strip notes the viewer may not read.

        Covers list, retrieve and by_question, since all three go through get_serializer().
        """
        context = super().get_serializer_context()
        viewer, _ = _resolve_viewer(self.request)
        context['note_visible_author_ids'] = NoteVisibilityResolver(viewer)
        return context

    @action(detail=False, methods=['get'], url_path='my_answered_questions')
    def my_answered_questions(self, request):
        """Lightweight endpoint: returns only the question numbers a user has answered."""
        user_id = request.query_params.get('user')
        if not user_id:
            return Response({'answered_question_numbers': []})
        numbers = list(
            UserAnswer.objects.filter(user_id=user_id, question__is_disabled=False)
            .values_list('question__question_number', flat=True)
            .distinct()
        )
        return Response({'answered_question_numbers': sorted(numbers)})

    @action(detail=False, methods=['get'], url_path='exclusions')
    def exclusions(self, request):
        """The user's answers that currently exclude someone from Results, for the filter panel.

        With `all=1`, every answer that could carry an exclusion is listed, so the panel can
        offer questions to start excluding on. Allowed and blocked values are worked out here
        so the panel offers exactly what `update` will accept: the answer payload elsewhere
        omits a question's answer options.
        """
        user_id = request.query_params.get('user')
        if not user_id:
            return Response({'error': 'user is required'}, status=status.HTTP_400_BAD_REQUEST)
        include_all = request.query_params.get('all') in ('1', 'true')

        answers = UserAnswer.objects.filter(user_id=user_id, question__is_disabled=False)
        if not include_all:
            answers = answers.exclude(excluded_answer_values=[])
        answers = (
            answers
            .select_related('question')
            .prefetch_related('question__answers')
            .order_by('question__question_number', 'question__group_number')
        )
        from .serializers import LightQuestionSerializer
        rows = []
        for answer in answers:
            blocked_value = _exclusion_blocked_for_answer(answer)
            excluded = _normalize_excluded_answer_values(
                answer.excluded_answer_values,
                question=answer.question,
                drop_unsupported=True,
                own_answer=blocked_value,
            )
            allowed = sorted(_allowed_excluded_answer_values_for_question(answer.question))
            if not excluded and not (include_all and allowed):
                continue
            blocked = [blocked_value] if blocked_value in DEFAULT_EXCLUDED_ANSWER_VALUES else []
            rows.append({
                'answer_id': str(answer.id),
                'question': LightQuestionSerializer(answer.question).data,
                'me_answer': answer.me_answer,
                'excluded_answer_values': excluded,
                'allowed_values': allowed,
                'blocked_values': blocked,
                'value_labels': {
                    str(option.value): option.answer_text
                    for option in answer.question.answers.all()
                    if option.answer_text
                },
            })
        return Response(rows)

    def create(self, request, *args, **kwargs):
        """
        Custom create method to handle user_id and question_id
        """
        try:
            # Extract user_id and question_id from request data
            user_id = request.data.get('user_id')
            question_id = request.data.get('question_id')
            
            if not user_id:
                return Response({
                    'error': 'user_id is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if not question_id:
                return Response({
                    'error': 'question_id is required'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Get user and question objects
            try:
                user = User.objects.get(id=user_id)
            except User.DoesNotExist:
                return Response({
                    'error': 'User not found'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            try:
                question = Question.objects.get(id=question_id, is_disabled=False)
            except Question.DoesNotExist:
                return Response({
                    'error': 'Question not found'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Extract other fields
            me_answer = request.data.get('me_answer', 1)
            me_open_to_all = _coerce_bool(request.data.get('me_open_to_all', False))
            me_importance = request.data.get('me_importance', 1)
            me_share = _coerce_bool(request.data.get('me_share', True))
            looking_for_answer = request.data.get('looking_for_answer', 1)
            looking_for_open_to_all = _coerce_bool(request.data.get('looking_for_open_to_all', False))
            looking_for_importance = request.data.get('looking_for_importance', 1)
            looking_for_share = _coerce_bool(request.data.get('looking_for_share', True))
            is_required_for_me = _coerce_bool(request.data.get('is_required_for_me', False))
            try:
                me_answer = _normalize_question_answer_value(me_answer, question, me_open_to_all)
                looking_for_answer = _normalize_question_answer_value(
                    looking_for_answer,
                    question,
                    looking_for_open_to_all,
                )
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            try:
                excluded_answer_values = _normalize_excluded_answer_values(
                    request.data.get('excluded_answer_values', []),
                    question=question,
                    own_answer=_exclusion_blocked_value(
                        question,
                        me_answer,
                        me_open_to_all,
                        looking_for_answer,
                        looking_for_open_to_all,
                    ),
                )
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

            me_note = None
            if 'me_note' in request.data:
                me_note, note_error = self._clean_me_note(request.data.get('me_note'))
                if note_error is not None:
                    return note_error

            # Sync UserRequiredQuestion (required for me is stored there; user can require without answering)
            self._sync_required_question(
                user,
                question,
                required_value=is_required_for_me,
                required_present=True,
            )

            # Create or update UserAnswer (no longer store is_required_for_me on UserAnswer)
            defaults = {
                'me_answer': me_answer,
                'me_open_to_all': me_open_to_all,
                'me_importance': me_importance,
                'me_share': me_share,
                'looking_for_answer': looking_for_answer,
                'looking_for_open_to_all': looking_for_open_to_all,
                'looking_for_importance': looking_for_importance,
                'looking_for_share': looking_for_share,
            }
            if 'excluded_answer_values' in request.data:
                defaults['excluded_answer_values'] = excluded_answer_values
            # Only when explicitly supplied: several answer-save flows POST without a
            # note, and an unconditional default would blank an existing one.
            if 'me_note' in request.data:
                defaults['me_note'] = me_note
                defaults['me_note_updated_at'] = timezone.now()

            user_answer, created = UserAnswer.objects.update_or_create(
                user=user,
                question=question,
                defaults=defaults
            )

            # Auto-feed: emit a question_answered activity. Debounce within 60s
            # for the same (user, question) pair to avoid spam from multi-field edits.
            try:
                recent_cutoff = timezone.now() - timedelta(seconds=60)
                qid_str = str(question.id)
                recent = FeedActivity.objects.filter(
                    user=user,
                    kind='question_answered',
                    created_at__gte=recent_cutoff,
                ).only('payload')
                already = any((a.payload or {}).get('question_id') == qid_str for a in recent)
                if not already:
                    FeedActivity.objects.create(
                        user=user,
                        kind='question_answered',
                        payload={
                            'question_id': qid_str,
                            'question_number': question.question_number,
                            'question_text': question.text or '',
                        },
                    )
            except Exception as e:
                logger.warning(f'Could not record question_answered activity: {e}')

            # Maintain total answer-row count.
            self._sync_answered_count(user)

            match_ready = (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS
            has_existing_compat = Compatibility.objects.filter(
                Q(user1=user) | Q(user2=user)
            ).exists()

            should_enqueue, force_enqueue = should_enqueue_after_answer(
                question_id=str(question.id),
                user=user,
                created=created,
            )

            if match_ready and not has_existing_compat:
                should_enqueue = True
                force_enqueue = True

            if should_enqueue:
                enqueue_user_for_recalculation(user, force=force_enqueue)
                process_user_compatibility_async(str(user.id))
            
            serializer = self.get_serializer(user_answer)
            status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
            return Response(serializer.data, status=status_code)
            
        except Exception as e:
            return Response({
                'error': f'Failed to create user answer: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def update(self, request, *args, **kwargs):
        """Update an existing answer and keep per-user required state in sync."""
        try:
            instance = self.get_object()
            data = request.data

            self._sync_required_question(
                instance.user,
                instance.question,
                required_value=data.get('is_required_for_me'),
                required_present='is_required_for_me' in data,
            )

            for field in [
                'me_answer',
                'me_open_to_all',
                'me_importance',
                'me_share',
                'looking_for_answer',
                'looking_for_open_to_all',
                'looking_for_importance',
                'looking_for_share',
            ]:
                if field in data:
                    value = data.get(field)
                    if field in {
                        'me_open_to_all',
                        'me_share',
                        'looking_for_open_to_all',
                        'looking_for_share',
                    }:
                        value = _coerce_bool(value)
                    setattr(instance, field, value)

            try:
                instance.me_answer = _normalize_question_answer_value(
                    instance.me_answer,
                    instance.question,
                    instance.me_open_to_all,
                )
                instance.looking_for_answer = _normalize_question_answer_value(
                    instance.looking_for_answer,
                    instance.question,
                    instance.looking_for_open_to_all,
                )
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

            if 'excluded_answer_values' in data:
                try:
                    instance.excluded_answer_values = _normalize_excluded_answer_values(
                        data.get('excluded_answer_values'),
                        question=instance.question,
                        own_answer=_exclusion_blocked_for_answer(instance),
                    )
                except ValueError as e:
                    return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

            # Handled outside the setattr loop above so the note gets length and
            # restricted-word validation instead of being written through raw.
            if 'me_note' in data:
                new_note, note_error = self._clean_me_note(data.get('me_note'))
                if note_error is not None:
                    return note_error
                if new_note != (instance.me_note or ''):
                    instance.me_note = new_note
                    instance.me_note_updated_at = timezone.now()

            instance.save()

            user = instance.user
            self._sync_answered_count(user)
            if (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS:
                enqueue_user_for_recalculation(user, force=True)
                process_user_compatibility_async(str(user.id))

            serializer = self.get_serializer(instance)
            return Response(serializer.data)
        except Exception as e:
            return Response({
                'error': f'Failed to update user answer: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def perform_create(self, serializer):
        serializer.save()

    def perform_destroy(self, instance):
        user = instance.user
        instance.delete()
        self._sync_answered_count(user)
        if (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS:
            enqueue_user_for_recalculation(user, force=True)
            process_user_compatibility_async(str(user.id))

    @action(detail=False, methods=['get'])
    def by_question(self, request):
        """Get answers for a specific question"""
        question_id = request.query_params.get('question_id')
        if question_id:
            answers = self.get_queryset().filter(question_id=question_id)
            serializer = self.get_serializer(answers, many=True)
            return Response(serializer.data)
        return Response({'error': 'question_id parameter required'}, status=400)

    @action(detail=False, methods=['post'])
    def undo_question(self, request):
        """Clear a user's answer to a question.

        With ``question_number``, delete every answer for that number (non-mandatory only).
        With ``question_id`` for an option of a grouped question (Ethnicity, Education, Ideology,
        ...), delete just that option's answer. A mandatory grouped question is satisfied by any
        one answered option, so this is allowed as long as another option stays answered.
        """
        user_id = request.data.get('user_id')
        question_number = request.data.get('question_number')
        question_id = request.data.get('question_id')

        if not user_id or (question_number is None and not question_id):
            return Response(
                {'error': 'user_id and question_number or question_id are required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.get(id=user_id)
        except (User.DoesNotExist, ValueError, DjangoValidationError):
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        if question_id:
            try:
                question = Question.objects.get(id=question_id)
            except (Question.DoesNotExist, ValueError, DjangoValidationError):
                return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)

            if question.question_type != 'grouped':
                return Response(
                    {'error': 'Only an option of a grouped question can be cleared on its own'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            answers = UserAnswer.objects.filter(user=user, question=question)
            if not answers.exists():
                return Response({'error': 'No answer to clear'}, status=status.HTTP_404_NOT_FOUND)

            if question.is_mandatory:
                other_answers = UserAnswer.objects.filter(
                    user=user, question__question_number=question.question_number
                ).exclude(question=question)
                if not other_answers.exists():
                    return Response(
                        {'error': 'Keep at least one answer for this question'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            deleted_count = answers.count()
            answers.delete()
            UserRequiredQuestion.objects.filter(user=user, question=question).delete()
        else:
            # Check that the question exists and is not mandatory
            questions_for_number = Question.objects.filter(question_number=question_number)
            if not questions_for_number.exists():
                return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)

            if questions_for_number.filter(is_mandatory=True).exists():
                return Response({'error': 'Cannot undo mandatory questions'}, status=status.HTTP_400_BAD_REQUEST)

            # Delete all answers for this question_number
            answers = UserAnswer.objects.filter(user=user, question__question_number=question_number)
            deleted_count = answers.count()
            answers.delete()

            # Clean up UserRequiredQuestion for these questions
            UserRequiredQuestion.objects.filter(user=user, question__question_number=question_number).delete()

        self._sync_answered_count(user)

        # Queue compatibility recalculation; the job processor handles the expensive work.
        if (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS:
            enqueue_user_for_recalculation(user, force=True)
            process_user_compatibility_async(str(user.id))

        return Response({'deleted_count': deleted_count, 'questions_answered_count': user.questions_answered_count})


class UserRequiredQuestionViewSet(viewsets.ModelViewSet):
    """List/add/remove questions a user marks as required for matching (independent of having answered)."""
    serializer_class = UserRequiredQuestionSerializer
    permission_classes = [permissions.AllowAny]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        user_id = self.request.query_params.get('user')
        enabled = UserRequiredQuestion.objects.filter(question__is_disabled=False)
        if user_id:
            return enabled.filter(user_id=user_id).select_related('question', 'user').order_by('id')
        if self.request.user.is_authenticated:
            return enabled.filter(user=self.request.user).select_related('question', 'user').order_by('id')
        return UserRequiredQuestion.objects.none()

    def create(self, request, *args, **kwargs):
        question_id = request.data.get('question_id')
        if not question_id:
            return Response({'error': 'question_id is required'}, status=status.HTTP_400_BAD_REQUEST)
        user = request.user if request.user.is_authenticated else None
        if not user:
            user_id = request.data.get('user_id')
            if not user_id:
                return Response({'error': 'user_id or authentication required'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                user = User.objects.get(id=user_id)
            except User.DoesNotExist:
                return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            question = Question.objects.get(id=question_id, is_disabled=False)
        except Question.DoesNotExist:
            return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)
        obj, created = UserRequiredQuestion.objects.get_or_create(user=user, question=question)

        # Queue recalculation since the required set changed.
        if created and (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS:
            enqueue_user_for_recalculation(user, force=True)
            process_user_compatibility_async(str(user.id))

        serializer = self.get_serializer(obj)
        return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def perform_destroy(self, instance):
        user = instance.user
        instance.delete()
        if (user.questions_answered_count or 0) >= MIN_MATCHABLE_ANSWERS:
            enqueue_user_for_recalculation(user, force=True)
            process_user_compatibility_async(str(user.id))


class SavedResultFilterViewSet(viewsets.ModelViewSet):
    """A user's named Results filter presets. The owner comes from the session or user_id,
    the same way UserRequiredQuestionViewSet resolves it."""
    serializer_class = SavedResultFilterSerializer
    permission_classes = [permissions.AllowAny]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']
    pagination_class = None

    def _owner(self):
        if not hasattr(self, '_cached_owner'):
            self._cached_owner, _ = _resolve_viewer(self.request)
        return self._cached_owner

    def get_queryset(self):
        owner = self._owner()
        if not owner:
            return SavedResultFilter.objects.none()
        return SavedResultFilter.objects.filter(user=owner)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['owner'] = self._owner()
        return context

    def create(self, request, *args, **kwargs):
        owner = self._owner()
        if not owner:
            return Response({'error': 'user_id or authentication required'}, status=status.HTTP_400_BAD_REQUEST)
        if SavedResultFilter.objects.filter(user=owner).count() >= SavedResultFilter.MAX_PER_USER:
            return Response(
                {'error': f'You can save up to {SavedResultFilter.MAX_PER_USER} filters. Delete one first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(user=owner)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class CompatibilityViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = CompatibilitySerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['overall_compatibility', 'compatible_with_me', 'im_compatible_with']
    ordering = ['-overall_compatibility']

    def get_queryset(self):
        return Compatibility.objects.all()

    @action(detail=False, methods=['get'])
    def top_matches(self, request):
        """Get top compatibility matches"""
        limit = int(request.query_params.get('limit', 10))
        compatibilities = self.get_queryset().order_by('-overall_compatibility')[:limit]
        serializer = self.get_serializer(compatibilities, many=True)
        return Response(serializer.data)


class UserResultViewSet(viewsets.ModelViewSet):
    serializer_class = UserResultSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return UserResult.objects.filter(user__is_disabled=False, result_user__is_disabled=False)

    def get_permissions(self):
        # The site writes tags only through toggle_tag and send_note, which act as the signed-in
        # member. The raw create / update / delete routes would let anyone write any pair.
        if self.action in {'create', 'update', 'partial_update', 'destroy'}:
            return [IsDashboardAdmin()]
        return super().get_permissions()

    def perform_create(self, serializer):
        serializer.save()

    @staticmethod
    def _acting_user(request, claimed_id):
        """The signed-in member these writes act as. The browser used to say who it was in the
        body, so anyone could tag or message as someone else. A body id that isn't the session's
        user is refused rather than ignored, so a stale tab can't act as the wrong account."""
        user = request.user
        if not user or not user.is_authenticated:
            return None, Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
        if getattr(user, 'is_disabled', False):
            return None, Response({'error': 'Account disabled'}, status=status.HTTP_403_FORBIDDEN)
        if claimed_id and str(claimed_id) != str(user.id):
            return None, Response({'error': 'You can only act as yourself.'}, status=status.HTTP_403_FORBIDDEN)
        return user, None

    @action(detail=False, methods=['get'])
    def by_tag(self, request):
        """Get results by tag"""
        tag = request.query_params.get('tag')
        if tag:
            results = self.get_queryset().filter(tag=tag)
            serializer = self.get_serializer(results, many=True)
            return Response(serializer.data)
        return Response({'error': 'tag parameter required'}, status=400)

    @action(detail=False, methods=['get'])
    def liked(self, request):
        """Get liked users"""
        results = self.get_queryset().filter(tag__in=['liked', 'hot', 'approve'])
        serializer = self.get_serializer(results, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def matches(self, request):
        """Get matched users"""
        results = self.get_queryset().filter(tag='matched')
        serializer = self.get_serializer(results, many=True)
        return Response(serializer.data)

    @staticmethod
    def _drop_their_like(user, result_user):
        """Hiding or unapproving someone also withdraws their like on you. Only ever deletes:
        the app used to toggle that like from the browser, which created one when there was none."""
        UserResult.objects.filter(user=result_user, result_user=user, tag='like').delete()

    @action(detail=False, methods=['post'])
    def toggle_tag(self, request):
        """Toggle a tag for a user - add if doesn't exist, remove if exists"""
        user, denied = self._acting_user(request, request.data.get('user_id'))
        if denied:
            return denied
        user_id = user.id
        result_user_id = request.data.get('result_user_id')
        tag = request.data.get('tag')

        if not all([result_user_id, tag]):
            return Response(
                {'error': 'result_user_id and tag are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Normalize tag to lowercase
        tag = tag.lower()

        try:
            result_user = User.objects.get(id=result_user_id, is_disabled=False)
        except User.DoesNotExist as e:
            return Response(
                {'error': 'User not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Check if tag exists
        user_result = UserResult.objects.filter(
            user=user,
            result_user=result_user,
            tag=tag
        ).first()
        

        if user_result:
            # Tag exists, remove it
            user_result.delete()
            if tag == 'approve':
                self._drop_their_like(user, result_user)
            return Response({
                'action': 'removed',
                'tag': tag,
                'user_id': str(user_id),
                'result_user_id': str(result_user_id)
            })
        else:
            # Gate: if tag is 'like' and the target user requires approval before likes,
            # block the new like unless the target has approved (or liked) the liker.
            if tag == 'like' and getattr(result_user, 'require_approval_for_likes', True):
                target_approved_liker = UserResult.objects.filter(
                    user=result_user, result_user=user, tag__in=['approve', 'like']
                ).exists()
                if not target_approved_liker:
                    return Response(
                        {
                            'error': 'approval_required',
                            'message': 'This user needs to approve you before you can like them.'
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

            # Gate: if tag is 'like' and the target user requires answered required questions,
            # block the new like unless the liker has answered all of target's required questions.
            if tag == 'like' and getattr(result_user, 'require_answers_for_likes', False):
                required_qids = set(
                    UserRequiredQuestion.objects.filter(
                        user=result_user, question__is_disabled=False,
                    ).values_list('question_id', flat=True)
                )
                if required_qids:
                    answered_qids = set(
                        UserAnswer.objects.filter(
                            user=user, question_id__in=required_qids
                        ).values_list('question_id', flat=True)
                    )
                    if not required_qids.issubset(answered_qids):
                        return Response(
                            {
                                'error': 'required_questions_unanswered',
                                'message': "You must answer all of this user's required questions before you can like them."
                            },
                            status=status.HTTP_403_FORBIDDEN,
                        )

            user_result, _ = create_user_result_with_notifications(user, result_user, tag)
            if tag == 'hide':
                self._drop_their_like(user, result_user)
            if tag in {'approve', 'like'}:
                simulate_dummy_reciprocation(user_result)

            serializer = self.get_serializer(user_result)
            return Response({
                'action': 'added',
                'tag': tag,
                'user_id': str(user_id),
                'result_user_id': str(result_user_id),
                'data': serializer.data
            }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'])
    def user_tags(self, request):
        """Get all tags for a specific user pair"""
        user_id = request.query_params.get('user_id')
        result_user_id = request.query_params.get('result_user_id')


        if not user_id or not result_user_id:
            return Response(
                {'error': 'user_id and result_user_id are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        tags = UserResult.objects.filter(
            user_id=user_id,
            result_user_id=result_user_id
        ).values_list('tag', flat=True)

        tags_list = list(tags)

        return Response({'tags': tags_list})

    @action(detail=False, methods=['get'])
    def incoming_tags(self, request):
        """Tags other users have applied TO this user, keyed by who applied them.

        `user_tags` answers one pair at a time, so the results grid was fetching it once per
        card and still only learned what the viewer had done to each profile. Nothing told a
        viewer that someone had already liked or approved *them* — that only surfaced after
        they liked the person back. One query answers it for the whole page.
        """
        user_id = request.query_params.get('user_id')
        if not user_id:
            return Response(
                {'error': 'user_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        pairs = UserResult.objects.filter(
            result_user_id=user_id, user__is_disabled=False,
        ).values_list('user_id', 'tag')

        tags_by_user = {}
        for other_user_id, tag in pairs:
            tags_by_user.setdefault(str(other_user_id), []).append(tag)

        return Response({'tags_by_user': tags_by_user})

    @action(detail=False, methods=['post'])
    def claim_match_celebration(self, request):
        """Hand back one match the member hasn't been shown yet and mark it shown, or null.

        Pass result_user_id to ask about one person only. A match counts as new again only if
        the pair unmatched and matched again, i.e. either like is newer than the last showing.
        """
        user, denied = self._acting_user(request, request.data.get('user_id'))
        if denied:
            return denied
        # An admin looking around as this member must not use up the member's pop-up.
        if request.session.get('impostor_admin_user_id'):
            return Response({'match': None})

        result_user_id = request.data.get('result_user_id')
        if result_user_id:
            try:
                result_user_id = UUID(str(result_user_id))
            except ValueError:
                return Response({'error': 'result_user_id is invalid'}, status=status.HTTP_400_BAD_REQUEST)

        like_back = UserResult.objects.filter(user=OuterRef('result_user'), result_user=user, tag='like')
        unseen = UserResult.objects.filter(user=user, tag='like', result_user__is_disabled=False).filter(
            Q(Exists(like_back), match_seen_at__isnull=True)
            | Q(Exists(like_back.filter(created_at__gt=OuterRef('match_seen_at'))))
        )
        if result_user_id:
            unseen = unseen.filter(result_user_id=result_user_id)

        for like in unseen.select_related('result_user').order_by('-created_at'):
            # Only the request that changes the row shows the pop-up, so two tabs can't both.
            claimed = UserResult.objects.filter(id=like.id, match_seen_at=like.match_seen_at)
            if claimed.update(match_seen_at=timezone.now()):
                matched = like.result_user
                return Response({'match': {
                    'id': str(matched.id),
                    'name': matched.first_name or matched.username,
                    'profile_photo': matched.profile_photo or None,
                }})
        return Response({'match': None})

    @action(detail=False, methods=['post'])
    def send_note(self, request):
        """Send a note to another user (appears in notifications and as first message in chat)"""
        sender, denied = self._acting_user(request, request.data.get('sender_id'))
        if denied:
            return denied
        recipient_id = request.data.get('recipient_id')
        note = request.data.get('note')

        if not all([recipient_id, note]):
            return Response(
                {'error': 'recipient_id and note are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        note = str(note).strip()
        if len(note) > Notification.MAX_USER_NOTE_LENGTH:
            return Response(
                {'error': f'Notes must be {Notification.MAX_USER_NOTE_LENGTH} characters or fewer.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            recipient = User.objects.get(id=recipient_id, is_disabled=False)
        except User.DoesNotExist:
            return Response(
                {'error': 'User not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Create notification with note
        notification = Notification.objects.create(
            recipient=recipient,
            sender=sender,
            notification_type='note',
            note=note
        )
        logger.info(f"Created note notification from {sender.username} to {recipient.username}")

        # Get or create conversation with consistent ordering (smaller ID first)
        if str(sender.id) < str(recipient.id):
            p1_id, p2_id = sender.id, recipient.id
        else:
            p1_id, p2_id = recipient.id, sender.id

        conversation = Conversation.objects.filter(
            participant1_id=p1_id,
            participant2_id=p2_id
        ).first()

        if not conversation:
            conversation = Conversation.objects.create(
                participant1_id=p1_id,
                participant2_id=p2_id
            )

        # Create message in conversation
        message = Message.objects.create(
            conversation=conversation,
            sender=sender,
            receiver=recipient,
            content=note
        )
        logger.info(f"Created note message from {sender.username} to {recipient.username} in conversation {conversation.id}")

        return Response({
            'success': True,
            'notification_id': str(notification.id),
            'message_id': str(message.id),
            'conversation_id': str(conversation.id)
        }, status=status.HTTP_201_CREATED)


class UserTagViewSet(viewsets.ModelViewSet):
    serializer_class = UserTagSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return UserTag.objects.all()

    def perform_create(self, serializer):
        serializer.save()

    @action(detail=False, methods=['get'])
    def by_tag(self, request):
        """Get tags by type"""
        tag = request.query_params.get('tag')
        if tag:
            tags = self.get_queryset().filter(tag=tag)
            serializer = self.get_serializer(tags, many=True)
            return Response(serializer.data)
        return Response({'error': 'tag parameter required'}, status=400)

    @action(detail=False, methods=['get'])
    def liked(self, request):
        """Get liked users"""
        tags = self.get_queryset().filter(tag__in=['liked', 'hot', 'approve'])
        serializer = self.get_serializer(tags, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def matches(self, request):
        """Get matched users"""
        tags = self.get_queryset().filter(tag='matched')
        serializer = self.get_serializer(tags, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def received(self, request):
        """Get all tags received by users"""
        tags = self.get_queryset()
        serializer = self.get_serializer(tags, many=True)
        return Response(serializer.data)


class MessageViewSet(viewsets.ModelViewSet):
    serializer_class = MessageSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at']
    ordering = ['created_at']

    def get_queryset(self):
        return Message.objects.all()

    def perform_create(self, serializer):
        serializer.save()

    @action(detail=False, methods=['get'])
    def conversations(self, request):
        """Get all conversations"""
        messages = self.get_queryset()
        serializer = self.get_serializer(messages, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def with_user(self, request):
        """Get messages with a specific user"""
        user_id = request.query_params.get('user_id')
        if user_id:
            messages = self.get_queryset().filter(
                Q(sender_id=user_id) | Q(receiver_id=user_id)
            )
            serializer = self.get_serializer(messages, many=True)
            return Response(serializer.data)
        return Response({'error': 'user_id parameter required'}, status=400)

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        """Mark a message as read"""
        message = self.get_object()
        message.is_read = True
        message.save()
        return Response({'status': 'marked as read'})


class PictureModerationViewSet(viewsets.ModelViewSet):
    serializer_class = PictureModerationSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['submitted_at', 'moderated_at', 'status']
    ordering = ['-submitted_at']

    def _get_admin_user(self, request):
        """Resolve the acting admin from an explicit user_id (query param or
        body). Accepts either the custom is_admin flag (the convention used
        by broadcast_history/_resolve_viewer) or Django's built-in is_staff
        (what the original, pre-fix code checked) -- some real accounts have
        one set but not the other. Returns None if missing/invalid rather
        than raising, so callers can fail closed.
        """
        user_id = request.query_params.get('user_id')
        if not user_id:
            try:
                user_id = (request.data or {}).get('user_id')
            except Exception:
                user_id = None
        if not user_id:
            return None
        try:
            user = User.objects.get(id=user_id)
        except Exception:
            return None
        if user.is_admin or user.is_staff:
            return user
        return None

    def get_queryset(self):
        if self._get_admin_user(self.request):
            return PictureModeration.objects.all()
        if self.request.user.is_authenticated:
            return PictureModeration.objects.filter(user=self.request.user)
        return PictureModeration.objects.none()

    def perform_create(self, serializer):
        serializer.save()

    @action(detail=False, methods=['get'])
    def pending(self, request):
        """Get pending picture moderations (admin only)"""
        if not self._get_admin_user(request):
            return Response({'error': 'Admin only'}, status=403)

        pending_moderations = PictureModeration.objects.filter(status='pending')
        serializer = self.get_serializer(pending_moderations, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def queue(self, request):
        """Get picture moderation queue (admin only)"""
        if not self._get_admin_user(request):
            return Response({'error': 'Admin only'}, status=403)

        # Get pending moderations with user details
        moderations = PictureModeration.objects.filter(status='pending').select_related('user')
        
        # Format data for frontend
        queue_data = []
        for moderation in moderations:
            # Use picture_url if available, otherwise fall back to picture.url
            picture_url = moderation.picture_url
            if not picture_url and moderation.picture:
                picture_url = moderation.picture.url

            queue_data.append({
                'id': moderation.id,
                'user': {
                    'id': moderation.user.id,
                    'first_name': moderation.user.first_name,
                    'last_name': moderation.user.last_name,
                    'email': moderation.user.email,
                    'profile_photo': moderation.user.profile_photo,
                },
                'picture': picture_url,
                'submitted_date': moderation.submitted_at,
                'status': moderation.status,
                'moderation_reason': moderation.moderator_notes,
                'previous_rejections': 0,  # You can implement this logic
            })
        
        return Response(queue_data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a picture (admin only)"""
        if not self._get_admin_user(request):
            return Response({'error': 'Admin only'}, status=403)

        moderation = self.get_object()

        # Update user's profile photo with the approved picture URL
        if moderation.picture_url:
            user = moderation.user
            user.profile_photo = moderation.picture_url
            user.save()
            print(f"✅ Updated user {user.id} profile_photo to: {moderation.picture_url}")

        moderation.status = 'approved'
        moderation.moderated_at = timezone.now()
        moderation.save()

        return Response({
            'status': 'approved',
            'user_id': str(moderation.user.id),
            'picture_url': moderation.picture_url
        })

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Reject a picture (admin only)"""
        if not self._get_admin_user(request):
            return Response({'error': 'Admin only'}, status=403)

        moderation = self.get_object()
        reason = request.data.get('reason', '')
        
        moderation.status = 'rejected'
        moderation.moderator_notes = reason
        moderation.moderated_at = timezone.now()
        moderation.save()

        return Response({'status': 'rejected'})


class UserReportViewSet(viewsets.ModelViewSet):
    serializer_class = UserReportSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at', 'resolved_at', 'status']
    ordering = ['-created_at']

    def get_queryset(self):
        # For admin actions (resolve, reported_users, pending), return all reports
        if self.action in ['resolve', 'reported_users', 'pending', 'list']:
            return UserReport.objects.all()
        if self.request.user.is_authenticated and self.request.user.is_staff:
            return UserReport.objects.all()
        return UserReport.objects.all()  # AllowAny for testing

    def perform_create(self, serializer):
        # Get reporter and reported_user IDs from request data
        reporter_id = self.request.data.get('reporter')
        reported_user_id = self.request.data.get('reported_user')

        # Get the User objects
        reporter = User.objects.get(id=reporter_id)
        reported_user = User.objects.get(id=reported_user_id)

        serializer.save(reporter=reporter, reported_user=reported_user)

    @action(detail=False, methods=['get'])
    def pending(self, request):
        """Get pending reports (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        pending_reports = UserReport.objects.filter(status='pending')
        serializer = self.get_serializer(pending_reports, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def reported_users(self, request):
        """Get reported users with details (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        # Get only pending reports with user details
        reports = UserReport.objects.select_related('reported_user', 'reporter').filter(status='pending')
        
        # Group by reported user and aggregate data
        reported_users_data = {}
        for report in reports:
            user_id = report.reported_user.id
            if user_id not in reported_users_data:
                reported_users_data[user_id] = {
                    'id': str(user_id),
                    'user': {
                        'id': str(report.reported_user.id),
                        'first_name': report.reported_user.first_name,
                        'last_name': report.reported_user.last_name,
                        'email': report.reported_user.email,
                        'profile_photo': report.reported_user.profile_photo or None,
                    },
                    'report_ids': [str(report.id)],
                    'report_reasons': [report.reason_category],
                    'report_reason': report.reason_category,
                    'report_reason_detail': report.reason or '',
                    'report_reason_details': {report.reason_category: report.reason} if report.reason else {},
                    'report_date': report.created_at,
                    'report_count': 1,
                    'status': report.status,
                    'reporter_count': 1,
                    'last_reported': report.created_at,
                    'current_restriction': report.reported_user.is_banned,
                    'restriction_type': report.reported_user.restriction_type,
                }
            else:
                reported_users_data[user_id]['report_ids'].append(str(report.id))
                if report.reason_category not in reported_users_data[user_id]['report_reasons']:
                    reported_users_data[user_id]['report_reasons'].append(report.reason_category)
                # Collect reason details per category
                if report.reason and report.reason_category not in reported_users_data[user_id]['report_reason_details']:
                    reported_users_data[user_id]['report_reason_details'][report.reason_category] = report.reason
                reported_users_data[user_id]['report_count'] += 1
                reported_users_data[user_id]['reporter_count'] += 1
                if report.created_at > reported_users_data[user_id]['last_reported']:
                    reported_users_data[user_id]['last_reported'] = report.created_at
                    reported_users_data[user_id]['report_reason'] = report.reason_category

        # Compute severity based on report count
        for data in reported_users_data.values():
            count = data['report_count']
            if count >= 6:
                data['severity'] = 'critical'
            elif count >= 4:
                data['severity'] = 'high'
            elif count >= 2:
                data['severity'] = 'medium'
            else:
                data['severity'] = 'low'

        return Response(list(reported_users_data.values()))

    @action(detail=True, methods=['post'])
    def resolve(self, request, pk=None):
        """Resolve a report (admin only)"""
        # Removed staff requirement for testing
        # if not request.user.is_staff:
        #     return Response({'error': 'Staff only'}, status=403)
        
        report = self.get_object()
        action = request.data.get('action', 'dismiss')
        
        if action == 'dismiss':
            # Dismiss all pending reports for this user
            UserReport.objects.filter(
                reported_user=report.reported_user,
                status='pending'
            ).update(status='dismissed', resolved_at=timezone.now())
            return Response({'status': 'dismissed'})

        elif action == 'restrict':
            # Apply temporary restriction to reported user
            duration = request.data.get('duration', 30)
            reported_user = report.reported_user
            _apply_user_restriction(
                reported_user,
                'temporary',
                duration,
                report.reason_category,
                report.reason or '',
            )

            # Resolve all pending reports for this user
            UserReport.objects.filter(
                reported_user=reported_user,
                status='pending'
            ).update(status='resolved', resolved_at=timezone.now())

            return Response({'status': 'restricted'})

        elif action == 'permanent':
            # Apply permanent restriction to reported user
            reported_user = report.reported_user
            _apply_user_restriction(
                reported_user,
                'permanent',
                0,
                report.reason_category,
                report.reason or '',
            )

            # Resolve all pending reports for this user
            UserReport.objects.filter(
                reported_user=reported_user,
                status='pending'
            ).update(status='resolved', resolved_at=timezone.now())

            return Response({'status': 'permanently_banned'})

        return Response({'error': 'Invalid action'}, status=400)


class StatsViewSet(viewsets.ViewSet):
    """Dashboard statistics endpoint"""
    permission_classes = [permissions.AllowAny]

    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        """Get dashboard statistics"""
        from datetime import timedelta

        now = timezone.now()
        day_ago = now - timedelta(days=1)
        week_ago = now - timedelta(days=7)
        month_ago = now - timedelta(days=30)
        year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

        active_users = User.objects.filter(is_banned=False)

        total_users = active_users.count()
        daily_active = active_users.filter(last_login__gte=day_ago).count()
        weekly_active = active_users.filter(last_login__gte=week_ago).count()
        monthly_active = active_users.filter(last_login__gte=month_ago).count()
        new_users_this_year = active_users.filter(date_joined__gte=year_start).count()

        total_matches = UserResult.objects.filter(tag='matched').count()
        total_likes = UserResult.objects.filter(tag='like').count()
        total_approves = UserResult.objects.filter(tag='approve').count()

        return Response({
            'total_users': total_users,
            'daily_active_users': daily_active,
            'weekly_active_users': weekly_active,
            'monthly_active_users': monthly_active,
            'new_users_this_year': new_users_this_year,
            'total_matches': total_matches,
            'total_likes': total_likes,
            'total_approves': total_approves
        })

    @action(detail=False, methods=['get'])
    def timeseries(self, request):
        """Get time-series data for charts"""
        from datetime import timedelta, datetime
        from api.models import DailyMetric

        # Check if start_date and end_date are provided
        start_date_param = request.query_params.get('start_date')
        end_date_param = request.query_params.get('end_date')

        if start_date_param and end_date_param:
            # Use specific date range
            try:
                start_date = datetime.fromisoformat(start_date_param).date()
                end_date = datetime.fromisoformat(end_date_param).date()
                days = (end_date - start_date).days + 1
            except ValueError:
                return Response({'error': 'Invalid date format'}, status=400)
        else:
            # Use period parameter (default: 30 days from today)
            period = request.query_params.get('period', '30')
            try:
                days = int(period)
            except ValueError:
                days = 30

            end_date = timezone.now().date()
            start_date = end_date - timedelta(days=days - 1)

        metrics = DailyMetric.objects.filter(
            date__gte=start_date,
            date__lte=end_date
        ).order_by('date')

        # Format data for frontend
        data = []
        for metric in metrics:
            data.append({
                'date': metric.date.isoformat(),
                'users': metric.active_users,
                'approves': metric.total_approves,
                'likes': metric.total_likes,
                'matches': metric.total_matches,
                'new_users': metric.new_users,
            })

        return Response({
            'period': days,
            'start_date': start_date.isoformat(),
            'end_date': end_date.isoformat(),
            'data': data
        })


class ControlsViewSet(viewsets.ModelViewSet):
    """ViewSet for managing Controls (app-wide configuration)"""
    serializer_class = ControlsSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing

    def get_queryset(self):
        return Controls.objects.all()

    @action(detail=False, methods=['get'])
    def current(self, request):
        """Get the current/active controls (creates default if none exists)"""
        controls = Controls.get_current()
        serializer = self.get_serializer(controls)
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        """Update controls values"""
        # Get the current controls or the one being updated
        if kwargs.get('pk'):
            instance = self.get_object()
        else:
            instance = Controls.get_current()

        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)


class NotificationViewSet(viewsets.ModelViewSet):
    """ViewSet for managing user notifications"""
    serializer_class = NotificationSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['created_at']
    ordering = ['-created_at']

    def get_queryset(self):
        """Only return notifications for the current user"""
        # For detail views (retrieve, update, destroy, mark_read), return all notifications
        # so we can look up by ID
        if self.action in ['retrieve', 'update', 'partial_update', 'destroy', 'mark_read']:
            return Notification.objects.all()

        # For testing, allow user_id parameter
        user_id = self.request.query_params.get('user_id')
        if user_id:
            return Notification.objects.filter(recipient_id=user_id).exclude(sender__is_disabled=True)

        if self.request.user.is_authenticated:
            return Notification.objects.filter(recipient=self.request.user).exclude(sender__is_disabled=True)
        return Notification.objects.none()

    @action(detail=False, methods=['get'])
    def unread_count(self, request):
        """Get count of unread notifications"""
        user_id = request.query_params.get('user_id')
        if user_id:
            count = Notification.objects.filter(recipient_id=user_id, is_read=False).exclude(
                sender__is_disabled=True
            ).count()
        elif request.user.is_authenticated:
            count = Notification.objects.filter(recipient=request.user, is_read=False).exclude(
                sender__is_disabled=True
            ).count()
        else:
            count = 0

        return Response({'count': count})

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        """Mark a notification as read"""
        notification = self.get_object()
        notification.is_read = True
        notification.save()

        serializer = self.get_serializer(notification)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def mark_all_read(self, request):
        """Mark all notifications as read for the current user"""
        user_id = request.query_params.get('user_id')
        if user_id:
            Notification.objects.filter(recipient_id=user_id, is_read=False).update(is_read=True)
        elif request.user.is_authenticated:
            Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)

        return Response({'status': 'all notifications marked as read'})

    @action(detail=False, methods=['post'], url_path='prompt_question')
    def prompt_question(self, request):
        """Ask another user to answer a question.

        Body: recipient_id, question_number, and user_id (the sender) when there is no session.
        Re-prompting while an earlier prompt for the same question is still unread is a no-op,
        so repeated taps cannot stack notifications.
        """
        sender, _ = _resolve_viewer(request)
        if not sender:
            return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)

        recipient_id = request.data.get('recipient_id')
        try:
            question_number = int(request.data.get('question_number'))
        except (TypeError, ValueError):
            return Response({'error': 'question_number is required'}, status=status.HTTP_400_BAD_REQUEST)
        if not recipient_id:
            return Response({'error': 'recipient_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            recipient = User.objects.get(id=recipient_id, is_banned=False, is_disabled=False)
        except (User.DoesNotExist, DjangoValidationError, ValueError):
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)
        if recipient.id == sender.id:
            return Response({'error': 'You cannot prompt yourself.'}, status=status.HTTP_400_BAD_REQUEST)

        # Grouped questions share a number across several rows; any one identifies the question.
        question = (
            Question.objects.filter(question_number=question_number, is_approved=True)
            .order_by('group_number', 'id')
            .first()
        )
        if not question:
            return Response({'error': 'Question not found'}, status=status.HTTP_404_NOT_FOUND)

        if not UserAnswer.objects.filter(user=sender, question__question_number=question_number).exists():
            return Response(
                {'error': 'not_answered', 'message': 'Answer this question before you can request it.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if UserAnswer.objects.filter(user=recipient, question__question_number=question_number).exists():
            return Response(
                {'error': 'already_answered', 'message': 'They have already answered this question.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        already_prompted = Notification.objects.filter(
            recipient=recipient,
            sender=sender,
            notification_type='question_prompt',
            related_question__question_number=question_number,
            is_read=False,
        ).exists()
        # Someone who hid the sender doesn't hear from them; the sender sees the same success.
        hidden_by_recipient = UserResult.objects.filter(user=recipient, result_user=sender, tag='hide').exists()
        if not already_prompted and not hidden_by_recipient:
            Notification.objects.create(
                recipient=recipient,
                sender=sender,
                notification_type='question_prompt',
                related_question=question,
            )

        return Response({'status': 'prompted', 'already_prompted': already_prompted})


class ConversationViewSet(viewsets.ModelViewSet):
    """ViewSet for managing conversations between users"""
    serializer_class = ConversationSerializer
    permission_classes = [permissions.AllowAny]  # Changed for testing
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['updated_at', 'created_at']
    ordering = ['-updated_at']

    def get_queryset(self):
        """Return conversations for the current user, only showing those with mutual likes (matches)"""
        # For detail views, return all conversations so we can look up by ID
        if self.action in ['retrieve', 'update', 'partial_update', 'destroy', 'messages', 'send_message', 'mark_messages_read']:
            return Conversation.objects.all()

        # For testing, allow user_id parameter
        user_id = self.request.query_params.get('user_id')
        current_user_id = user_id
        
        if not current_user_id and self.request.user.is_authenticated:
            current_user_id = str(self.request.user.id)
        
        if not current_user_id:
            return Conversation.objects.none()
        
        # Get conversations where the user is a participant
        conversations = Conversation.objects.filter(
            Q(participant1_id=current_user_id) | Q(participant2_id=current_user_id)
            )

        # Filter to only show conversations where there's a mutual like (match)
        # A match exists when:
        # - participant1 has liked participant2 (UserResult with user=participant1, result_user=participant2, tag='like')
        # - participant2 has liked participant1 (UserResult with user=participant2, result_user=participant1, tag='like')
        
        matched_conversations = conversations.filter(
            # Check if participant1 has liked participant2
            Exists(
                UserResult.objects.filter(
                    user_id=OuterRef('participant1_id'),
                    result_user_id=OuterRef('participant2_id'),
                    tag='like'
                )
            ),
            # Check if participant2 has liked participant1
            Exists(
                UserResult.objects.filter(
                    user_id=OuterRef('participant2_id'),
                    result_user_id=OuterRef('participant1_id'),
                    tag='like'
                )
            )
        )

        # Also include conversations where either participant is an admin
        admin_conversations = conversations.filter(
            Q(participant1__is_admin=True) | Q(participant2__is_admin=True)
        )

        return (matched_conversations | admin_conversations).exclude(
            Q(participant1__is_disabled=True) | Q(participant2__is_disabled=True)
        ).distinct()

    def get_serializer_context(self):
        """Add user_id to serializer context"""
        context = super().get_serializer_context()
        user_id = self.request.query_params.get('user_id')
        logger.info(f"ConversationViewSet.get_serializer_context: user_id={user_id}")
        if user_id:
            context['user_id'] = user_id
        logger.info(f"ConversationViewSet.get_serializer_context: context keys={context.keys()}")
        return context

    def list(self, request, *args, **kwargs):
        """List conversations with deduplication for same user pairs"""
        queryset = self.filter_queryset(self.get_queryset())
        
        # Deduplicate conversations that represent the same pair of users
        # Group by normalized participant pair (smaller ID first)
        conversation_map = {}
        
        for conv in queryset:
            # Normalize participant order (smaller ID first)
            p1_id = str(conv.participant1.id)
            p2_id = str(conv.participant2.id)
            if p1_id > p2_id:
                p1_id, p2_id = p2_id, p1_id
            
            pair_key = f"{p1_id}_{p2_id}"
            
            # Keep the conversation with the most recent update, or if equal, the one with messages
            if pair_key not in conversation_map:
                conversation_map[pair_key] = conv
            else:
                existing = conversation_map[pair_key]
                # Prefer conversation with messages, then most recent update
                existing_has_messages = existing.messages.exists()
                conv_has_messages = conv.messages.exists()
                
                if conv_has_messages and not existing_has_messages:
                    conversation_map[pair_key] = conv
                elif existing_has_messages and not conv_has_messages:
                    pass  # Keep existing
                elif conv.updated_at > existing.updated_at:
                    conversation_map[pair_key] = conv
        
        # Convert back to queryset-like list
        deduplicated_conversations = list(conversation_map.values())
        
        # Sort by updated_at descending
        deduplicated_conversations.sort(key=lambda x: x.updated_at, reverse=True)
        
        page = self.paginate_queryset(deduplicated_conversations)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        
        serializer = self.get_serializer(deduplicated_conversations, many=True)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        """Create a new conversation or return existing one"""
        user_id = request.data.get('user_id') or request.query_params.get('user_id')
        other_user_id = request.data.get('other_user_id')

        if not user_id or not other_user_id:
            return Response(
                {'error': 'Both user_id and other_user_id are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Ensure consistent ordering (smaller ID first)
        if str(user_id) < str(other_user_id):
            p1_id, p2_id = user_id, other_user_id
        else:
            p1_id, p2_id = other_user_id, user_id

        # Check if conversation already exists
        conversation = Conversation.objects.filter(
            participant1_id=p1_id,
            participant2_id=p2_id
        ).first()

        if not conversation:
            # Create new conversation
            conversation = Conversation.objects.create(
                participant1_id=p1_id,
                participant2_id=p2_id
            )

        serializer = self.get_serializer(conversation, context={'user_id': user_id})
        return Response(serializer.data, status=status.HTTP_201_CREATED if not conversation else status.HTTP_200_OK)

    @action(detail=True, methods=['get'])
    def messages(self, request, pk=None):
        """Get messages for a conversation"""
        conversation = self.get_object()
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 50))

        messages = conversation.messages.order_by('-created_at')
        total = messages.count()

        # Paginate
        start = (page - 1) * page_size
        end = start + page_size
        messages_page = messages[start:end]

        # Reverse to get oldest first for display
        messages_page = list(reversed(messages_page))

        serializer = MessageSerializer(messages_page, many=True)

        return Response({
            'results': serializer.data,
            'count': total,
            'page': page,
            'page_size': page_size,
            'has_more': end < total
        })

    @action(detail=True, methods=['post'])
    def send_message(self, request, pk=None):
        """Send a message in this conversation"""
        conversation = self.get_object()
        sender_id = request.data.get('sender_id')
        content = request.data.get('content')

        if not sender_id or not content:
            return Response(
                {'error': 'sender_id and content are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check for restricted words in message content
        from api.utils.word_filter import contains_restricted_words
        has_restricted, found_words = contains_restricted_words(content)
        if has_restricted:
            try:
                sender = User.objects.get(id=sender_id)
                sender.is_banned = True
                sender.ban_reason = f'Restricted words detected in message: {", ".join(found_words)}'
                sender.ban_date = timezone.now()
                sender.save(update_fields=['is_banned', 'ban_reason', 'ban_date'])
                posthog_capture(str(sender_id), 'user_auto_banned', {'reason': 'restricted_words', 'found_words_count': len(found_words)})
            except User.DoesNotExist:
                pass
            return Response({
                'error': f'Your message contains restricted words: {", ".join(found_words)}',
                'is_banned': True
            }, status=status.HTTP_400_BAD_REQUEST)

        # Determine receiver
        if str(conversation.participant1_id) == str(sender_id):
            receiver = conversation.participant2
        else:
            receiver = conversation.participant1

        # Create message
        message = Message.objects.create(
            conversation=conversation,
            sender_id=sender_id,
            receiver=receiver,
            content=content
        )

        # Update conversation's updated_at
        conversation.save()  # This will update the auto_now field
        posthog_capture(str(sender_id), 'message_sent_server', {'conversation_id': str(conversation.id), 'recipient_id': str(receiver.id)})

        serializer = MessageSerializer(message)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def mark_messages_read(self, request, pk=None):
        """Mark all messages in conversation as read for the current user"""
        conversation = self.get_object()
        user_id = request.data.get('user_id')

        if not user_id:
            return Response(
                {'error': 'user_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Mark all unread messages where this user is the receiver as read
        updated = conversation.messages.filter(
            receiver_id=user_id,
            is_read=False
        ).update(is_read=True)

        return Response({'marked_read': updated})

    @action(detail=False, methods=['get'])
    def unread_count(self, request):
        """Get total unread message count across all conversations"""
        user_id = request.query_params.get('user_id')

        if user_id:
            count = Message.objects.filter(
                receiver_id=user_id,
                is_read=False
            ).count()
        elif request.user.is_authenticated:
            count = Message.objects.filter(
                receiver=request.user,
                is_read=False
            ).count()
        else:
            count = 0

        return Response({'count': count})

    @action(detail=False, methods=['post'], authentication_classes=[], permission_classes=[permissions.AllowAny])
    def broadcast(self, request):
        """Send a message from admin to all active, non-admin, non-banned users.

        Creates conversations and messages so users see the message in chats,
        plus notifications so they see it in their notification list.
        The admin_conversations endpoint filters to only show conversations
        where a user has replied, so these don't clutter the admin's view.
        """
        sender_id = request.data.get('sender_id')
        content = request.data.get('content')

        if not sender_id or not content:
            return Response(
                {'error': 'sender_id and content are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            admin_user = User.objects.get(id=sender_id, is_admin=True)
        except User.DoesNotExist:
            return Response(
                {'error': 'Sender must be an admin'},
                status=status.HTTP_403_FORBIDDEN
            )

        recipients = list(User.objects.filter(is_admin=False, is_banned=False, is_active=True))
        admin_id_str = str(admin_user.id)

        conversations_to_create = []
        existing_conversations = {}

        # Find existing conversations with admin
        existing = Conversation.objects.filter(
            Q(participant1=admin_user) | Q(participant2=admin_user)
        )
        for conv in existing:
            other_id = str(conv.participant2_id) if str(conv.participant1_id) == admin_id_str else str(conv.participant1_id)
            existing_conversations[other_id] = conv

        # Create missing conversations
        for user in recipients:
            user_id_str = str(user.id)
            if user_id_str not in existing_conversations:
                if admin_id_str < user_id_str:
                    p1, p2 = admin_user, user
                else:
                    p1, p2 = user, admin_user
                conversations_to_create.append(
                    Conversation(participant1=p1, participant2=p2)
                )

        if conversations_to_create:
            Conversation.objects.bulk_create(conversations_to_create)
            # Re-fetch to get IDs
            new_convs = Conversation.objects.filter(
                Q(participant1=admin_user) | Q(participant2=admin_user)
            )
            for conv in new_convs:
                other_id = str(conv.participant2_id) if str(conv.participant1_id) == admin_id_str else str(conv.participant1_id)
                existing_conversations[other_id] = conv

        # Bulk-create messages and notifications
        messages = []
        notifications = []
        for user in recipients:
            conv = existing_conversations.get(str(user.id))
            if conv:
                messages.append(Message(
                    conversation=conv,
                    sender=admin_user,
                    receiver=user,
                    content=content
                ))
            notifications.append(Notification(
                recipient=user,
                sender=admin_user,
                notification_type='note',
                note=content[:500]
            ))

        Message.objects.bulk_create(messages)
        Notification.objects.bulk_create(notifications)

        # Touch conversations to update updated_at
        conv_ids = [c.id for c in existing_conversations.values()]
        Conversation.objects.filter(id__in=conv_ids).update(updated_at=timezone.now())

        return Response({'sent_count': len(recipients)})

    @action(detail=False, methods=['get'], authentication_classes=[], permission_classes=[permissions.AllowAny])
    def broadcast_history(self, request):
        """Get history of broadcast messages sent by admin.

        Groups messages by content and approximate send time (within 60 seconds)
        to identify individual broadcasts.
        """
        admin_id = request.query_params.get('user_id')
        if not admin_id:
            return Response({'error': 'user_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            admin_user = User.objects.get(id=admin_id, is_admin=True)
        except User.DoesNotExist:
            return Response({'error': 'User must be an admin'}, status=status.HTTP_403_FORBIDDEN)

        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 10))

        # Get all messages sent by admin, grouped by content and time
        from django.db.models import Count, Min
        from django.db.models.functions import TruncMinute

        broadcasts = (
            Message.objects.filter(sender=admin_user)
            .annotate(sent_minute=TruncMinute('created_at'))
            .values('content', 'sent_minute')
            .annotate(
                recipient_count=Count('id'),
                sent_at=Min('created_at'),
            )
            .order_by('-sent_at')
        )

        # Filter to only include actual broadcasts (sent to multiple users)
        broadcast_list = [
            {
                'content': b['content'],
                'recipient_count': b['recipient_count'],
                'sent_at': b['sent_at'].isoformat(),
            }
            for b in broadcasts
            if b['recipient_count'] > 1
        ]

        # Paginate
        total = len(broadcast_list)
        start = (page - 1) * page_size
        end = start + page_size
        page_results = broadcast_list[start:end]

        return Response({
            'results': page_results,
            'count': total,
            'next': page * page_size < total,
        })

    @action(detail=False, methods=['get'])
    def admin_conversations(self, request):
        """Get conversations for an admin user where the other user has replied.

        Only shows conversations that have at least one message from a non-admin user,
        so broadcast-only conversations don't clutter the admin's view.
        """
        admin_id = request.query_params.get('user_id')
        if not admin_id:
            return Response(
                {'error': 'user_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Only show conversations where a non-admin user has sent at least one message
        conversations = Conversation.objects.filter(
            Q(participant1_id=admin_id) | Q(participant2_id=admin_id)
        ).filter(
            Exists(
                Message.objects.filter(
                    conversation_id=OuterRef('id'),
                    sender__is_admin=False
                )
            )
        ).order_by('-updated_at')

        page = self.paginate_queryset(list(conversations))
        if page is not None:
            serializer = self.get_serializer(page, many=True, context={'user_id': admin_id})
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(conversations, many=True, context={'user_id': admin_id})
        return Response(serializer.data)


# ============================================================================
# FEED: posts, comments, reactions, activity
# ============================================================================

def _clean_ideal_match_questions(value):
    """The question ids shown in the Results "My ideal match" section, de-duplicated, or None to
    go back to showing every narrowing answer. Only the list is stored; answers are untouched."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError('ideal_match_questions must be a list of question ids')
    try:
        ids = list(dict.fromkeys(str(UUID(str(item))) for item in value))
    except (TypeError, ValueError, AttributeError):
        raise ValueError('ideal_match_questions must be a list of question ids')
    return ids


def _resolve_viewer(request):
    """Return (viewer_user, viewer_id_str) using session OR ?user_id query/body fallback."""
    if request.user.is_authenticated:
        if request.user.is_disabled:
            return None, None
        return request.user, str(request.user.id)
    user_id = request.query_params.get('user_id') if hasattr(request, 'query_params') else None
    if not user_id and request.method != 'GET':
        try:
            user_id = (request.data or {}).get('user_id')
        except Exception:
            user_id = None
    if user_id:
        try:
            u = User.objects.get(id=user_id, is_disabled=False)
            return u, str(u.id)
        except User.DoesNotExist:
            return None, None
    return None, None


def _resolve_audience_user_ids(viewer, audience: str):
    """Return user IDs whose posts/activities are visible to viewer for this audience.

    Note: only the 'all' audience includes the viewer themselves. The other filters
    show ONLY the people in that relationship group, not the viewer's own content.
    """
    my_results = UserResult.objects.filter(user=viewer, result_user__is_disabled=False)
    if audience == 'matches':
        my_likes = set(my_results.filter(tag='like').values_list('result_user_id', flat=True))
        likes_me = set(UserResult.objects.filter(result_user=viewer, tag='like').values_list('user_id', flat=True))
        return list(my_likes & likes_me)
    if audience == 'approved':
        return list(my_results.filter(tag='approve').values_list('result_user_id', flat=True))
    if audience == 'liked':
        return list(my_results.filter(tag='like').values_list('result_user_id', flat=True))
    # 'all' or unknown — everyone (including viewer)
    return list(User.objects.filter(is_banned=False, is_disabled=False).values_list('id', flat=True))


def _sync_post_hashtags(post, body):
    """Replace post.hashtags with the set extracted from body."""
    from .utils.hashtags import extract_hashtags
    new_tags = set(extract_hashtags(body))
    PostHashtag.objects.filter(post=post).delete()
    if new_tags:
        PostHashtag.objects.bulk_create([PostHashtag(post=post, tag=t) for t in new_tags])


class PostViewSet(viewsets.ModelViewSet):
    serializer_class = None  # set per-action via get_serializer_class
    permission_classes = [permissions.AllowAny]
    queryset = Post.objects.filter(is_deleted=False).select_related('author').prefetch_related('images', 'hashtags', 'reactions', 'comments')

    def get_serializer_class(self):
        from .serializers import PostSerializer
        return PostSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        _, viewer_id = _resolve_viewer(self.request)
        ctx['viewer_id'] = viewer_id
        return ctx

    def create(self, request, *args, **kwargs):
        from .serializers import PostSerializer
        viewer, viewer_id = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=status.HTTP_401_UNAUTHORIZED)
        body = (request.data.get('body') or '').strip()
        image_urls = request.data.get('image_urls') or []
        visibility = (request.data.get('visibility') or 'all').lower()
        valid_visibilities = {c[0] for c in Post.VISIBILITY_CHOICES}
        if visibility not in valid_visibilities:
            visibility = 'all'
        if not body and not image_urls:
            return Response({'error': 'Post must have a body or at least one image.'}, status=400)
        if len(body) > Post.MAX_BODY_LENGTH:
            return Response({'error': f'Body too long (max {Post.MAX_BODY_LENGTH} chars).'}, status=400)
        from api.utils.word_filter import validate_text_fields
        has_restricted, found_words = validate_text_fields(feed_post=body)
        if has_restricted:
            return Response(
                {'error': f'Your post contains restricted words: {", ".join(found_words)}'},
                status=400,
            )
        if not isinstance(image_urls, list) or len(image_urls) > PostImage.MAX_PER_POST:
            return Response({'error': f'Up to {PostImage.MAX_PER_POST} images per post.'}, status=400)

        post = Post.objects.create(author=viewer, body=body, visibility=visibility)
        if image_urls:
            PostImage.objects.bulk_create([
                PostImage(post=post, image_url=url, order=i) for i, url in enumerate(image_urls)
            ])
        _sync_post_hashtags(post, body)
        serializer = PostSerializer(post, context={'request': request, 'viewer_id': viewer_id})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        from .serializers import PostSerializer
        post = self.get_object()
        viewer, viewer_id = _resolve_viewer(request)
        if not viewer or str(post.author_id) != str(viewer.id):
            return Response({'error': 'Not your post.'}, status=status.HTTP_403_FORBIDDEN)
        new_body = request.data.get('body')
        new_visibility = request.data.get('visibility')

        changed = False
        update_fields = []

        if new_body is not None:
            new_body = new_body.strip()
            if len(new_body) > Post.MAX_BODY_LENGTH:
                return Response({'error': f'Body too long (max {Post.MAX_BODY_LENGTH} chars).'}, status=400)
            from api.utils.word_filter import validate_text_fields
            has_restricted, found_words = validate_text_fields(feed_post=new_body)
            if has_restricted:
                return Response(
                    {'error': f'Your post contains restricted words: {", ".join(found_words)}'},
                    status=400,
                )
            if new_body != post.body:
                PostRevision.objects.create(post=post, body=post.body)
                post.body = new_body
                post.edited_count = (post.edited_count or 0) + 1
                update_fields += ['body', 'edited_count']
                _sync_post_hashtags(post, new_body)
                changed = True

        if new_visibility is not None:
            v = str(new_visibility).lower()
            valid = {c[0] for c in Post.VISIBILITY_CHOICES}
            if v in valid and v != post.visibility:
                post.visibility = v
                update_fields.append('visibility')
                changed = True

        if changed:
            update_fields.append('updated_at')
            post.save(update_fields=update_fields)

        serializer = PostSerializer(post, context={'request': request, 'viewer_id': viewer_id})
        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        post = self.get_object()
        viewer, _ = _resolve_viewer(request)
        if not viewer or str(post.author_id) != str(viewer.id):
            return Response({'error': 'Not your post.'}, status=status.HTTP_403_FORBIDDEN)
        post.is_deleted = True
        post.save(update_fields=['is_deleted'])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='react')
    def react(self, request, pk=None):
        from .serializers import PostSerializer
        post = self.get_object()
        viewer, viewer_id = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=401)
        kind = (request.data.get('kind') or '').lower()
        if kind not in ('like', 'dislike'):
            return Response({'error': "kind must be 'like' or 'dislike'."}, status=400)
        existing = PostReaction.objects.filter(user=viewer, post=post).first()
        if existing:
            if existing.kind == kind:
                existing.delete()  # toggle off
            else:
                existing.kind = kind
                existing.save(update_fields=['kind'])
        else:
            PostReaction.objects.create(user=viewer, post=post, kind=kind)
        serializer = PostSerializer(post, context={'request': request, 'viewer_id': viewer_id})
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='revisions')
    def revisions(self, request, pk=None):
        from .serializers import PostRevisionSerializer
        post = self.get_object()
        viewer, _ = _resolve_viewer(request)
        if not viewer or str(post.author_id) != str(viewer.id):
            return Response({'error': 'Not your post.'}, status=403)
        return Response(PostRevisionSerializer(post.revisions.all(), many=True).data)


class PostCommentViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.AllowAny]
    queryset = PostComment.objects.filter(is_deleted=False).select_related('author', 'post')

    def get_serializer_class(self):
        from .serializers import PostCommentSerializer
        return PostCommentSerializer

    def list(self, request, *args, **kwargs):
        from .serializers import PostCommentSerializer
        post_id = request.query_params.get('post')
        author_id = request.query_params.get('author_id')
        qs = self.get_queryset()
        if post_id:
            qs = qs.filter(post_id=post_id)
        if author_id:
            viewer, _ = _resolve_viewer(request)
            if not viewer:
                return Response({'error': 'Authentication required'}, status=401)
            visible_post_ids = Post.objects.filter(is_deleted=False).filter(_post_visibility_filter(viewer)).values_list('id', flat=True)
            qs = qs.filter(author_id=author_id, post_id__in=visible_post_ids).select_related('author', 'post', 'post__author')
        qs = qs.order_by('-created_at' if author_id else 'created_at')
        return Response(PostCommentSerializer(qs, many=True).data)

    def create(self, request, *args, **kwargs):
        from .serializers import PostCommentSerializer
        viewer, _ = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=401)
        post_id = request.data.get('post')
        body = (request.data.get('body') or '').strip()
        if not post_id or not body:
            return Response({'error': 'post and body are required.'}, status=400)
        if len(body) > 1000:
            return Response({'error': 'Comment too long (max 1000 chars).'}, status=400)
        from api.utils.word_filter import validate_text_fields
        has_restricted, found_words = validate_text_fields(feed_comment=body)
        if has_restricted:
            return Response(
                {'error': f'Your comment contains restricted words: {", ".join(found_words)}'},
                status=400,
            )
        try:
            post = Post.objects.get(id=post_id, is_deleted=False)
        except Post.DoesNotExist:
            return Response({'error': 'Post not found.'}, status=404)
        comment = PostComment.objects.create(post=post, author=viewer, body=body)
        return Response(PostCommentSerializer(comment).data, status=201)

    def partial_update(self, request, *args, **kwargs):
        from .serializers import PostCommentSerializer
        comment = self.get_object()
        viewer, _ = _resolve_viewer(request)
        if not viewer or str(comment.author_id) != str(viewer.id):
            return Response({'error': 'Not your comment.'}, status=403)
        body = request.data.get('body')
        if body is None:
            return Response({'error': 'Nothing to update.'}, status=400)
        body = body.strip()
        if not body or len(body) > 1000:
            return Response({'error': 'Body required, max 1000 chars.'}, status=400)
        from api.utils.word_filter import validate_text_fields
        has_restricted, found_words = validate_text_fields(feed_comment=body)
        if has_restricted:
            return Response(
                {'error': f'Your comment contains restricted words: {", ".join(found_words)}'},
                status=400,
            )
        comment.body = body
        comment.save(update_fields=['body', 'updated_at'])
        return Response(PostCommentSerializer(comment).data)

    def destroy(self, request, *args, **kwargs):
        comment = self.get_object()
        viewer, _ = _resolve_viewer(request)
        if not viewer or str(comment.author_id) != str(viewer.id):
            return Response({'error': 'Not your comment.'}, status=403)
        comment.is_deleted = True
        comment.save(update_fields=['is_deleted'])
        return Response(status=204)


def _post_visibility_filter(viewer):
    """Build a Q expression that filters Posts the `viewer` is allowed to see based on each post's per-author privacy setting."""
    # Authors who have approved/liked/matched the viewer (their posts may be visible to viewer)
    authors_approving_me = list(UserResult.objects.filter(result_user=viewer, tag='approve').values_list('user_id', flat=True))
    authors_liking_me = list(UserResult.objects.filter(result_user=viewer, tag='like').values_list('user_id', flat=True))
    my_likes = set(UserResult.objects.filter(user=viewer, tag='like').values_list('result_user_id', flat=True))
    authors_matching_me = list(set(authors_liking_me) & my_likes)

    return (
        Q(author_id=viewer.id) |  # always see own posts
        Q(visibility='all') |
        Q(visibility='approved', author_id__in=authors_approving_me) |
        Q(visibility='liked', author_id__in=authors_liking_me) |
        Q(visibility='matched', author_id__in=authors_matching_me)
    )


class NoteVisibilityResolver:
    """Membership test for 'may `viewer` read this author's answer notes?'

    Mirrors the relationship logic of _activity_visibility_filter, but resolves per
    author id rather than to a Q: the answer row must still be returned to the
    viewer, only the note *field* is hidden. Consumed via serializer context as
    `note_visible_author_ids` -- see UserAnswerSerializer.get_me_note, which tests
    `author_id in <this object>`.

    Relationship sets and per-author settings are loaded lazily on first use and
    cached, so wiring this into a viewset's serializer context costs nothing on
    requests where no answer actually carries a note.
    """

    def __init__(self, viewer):
        self.viewer = viewer
        self._relationships = None
        self._visibility_cache = {}

    def _load_relationships(self):
        if self._relationships is None:
            viewer = self.viewer
            approving = set(UserResult.objects.filter(result_user=viewer, tag='approve').values_list('user_id', flat=True))
            liking = set(UserResult.objects.filter(result_user=viewer, tag='like').values_list('user_id', flat=True))
            my_likes = set(UserResult.objects.filter(user=viewer, tag='like').values_list('result_user_id', flat=True))
            self._relationships = (approving, liking, liking & my_likes)
        return self._relationships

    def __contains__(self, author_id):
        if self.viewer is None or author_id is None:
            return False
        # Authors always see their own notes.
        if author_id == self.viewer.id:
            return True

        if author_id not in self._visibility_cache:
            self._visibility_cache[author_id] = User.objects.filter(
                id=author_id
            ).values_list('note_visibility', flat=True).first()
        visibility = self._visibility_cache[author_id]

        if visibility == 'all':
            return True
        approving, liking, matching = self._load_relationships()
        if visibility == 'approved':
            return author_id in approving
        if visibility == 'liked':
            return author_id in liking
        if visibility == 'matched':
            return author_id in matching
        # 'none' (and any unknown value) is hidden from everyone but the author
        return False


# A burst of activity from one person used to fill the whole feed — onboarding alone emits an
# entry per mandatory question answered, so a new signup buried everyone else. Consecutive
# entries of the same kind from the same person are rolled into one card instead of being
# dropped, so nothing is lost and the bucket size stays tunable.
FEED_GROUP_WINDOW = timedelta(hours=2)
# How many of a group's payloads travel to the client. The card shows the first few and
# expands to the rest on tap, so this needs to cover a normal burst (onboarding is ~14)
# without shipping an unbounded list for someone who answers hundreds in a sitting.
FEED_GROUP_PAYLOAD_LIMIT = 25

# Activities that show one of the person's gallery pictures, keyed by payload['picture_id'].
PHOTO_ACTIVITY_KINDS = ('photo_added', 'primary_photo_changed')


def _drop_deleted_photo_activities(activities):
    """Drop photo activities whose picture has since been deleted.

    Deleting a picture removes its activities, but rows written before that cleanup existed
    would otherwise keep showing a photo the person took down.
    """
    def picture_id(activity):
        return (activity.payload or {}).get('picture_id')

    picture_ids = {picture_id(a) for a in activities if a.kind in PHOTO_ACTIVITY_KINDS} - {None}
    if not picture_ids:
        return activities
    live_ids = {
        str(pk) for pk in UserPicture.objects.filter(id__in=picture_ids).values_list('id', flat=True)
    }
    return [
        a for a in activities
        if a.kind not in PHOTO_ACTIVITY_KINDS or picture_id(a) is None or picture_id(a) in live_ids
    ]


def _attach_question_numbers(payloads):
    """Fill question_number into question_answered payloads recorded before it was stored."""
    missing = [p for p in payloads if p.get('question_id') and p.get('question_number') is None]
    if not missing:
        return
    numbers = {
        str(pk): number
        for pk, number in Question.objects.filter(
            id__in={p['question_id'] for p in missing}
        ).values_list('id', 'question_number')
    }
    for payload in missing:
        payload['question_number'] = numbers.get(payload['question_id'])


def _group_feed_activities(activities):
    """Collapse runs of same-user, same-kind activity into one entry each.

    `activities` must be newest-first. Grouping follows the gap between neighbouring entries
    rather than fixed clock buckets, so a burst that straddles the top of the hour still
    collapses into a single card.

    Returns a list of (representative_activity, group_members) newest-first, where the
    representative is the most recent entry of its group.
    """
    groups = []
    # (user_id, kind) -> index into `groups` of the run still open for that pair
    open_groups = {}

    for activity in activities:
        key = (activity.user_id, activity.kind)
        index = open_groups.get(key)

        if index is not None:
            members = groups[index][1]
            # Sorted newest-first, so the last member added is the oldest so far.
            if members[-1].created_at - activity.created_at <= FEED_GROUP_WINDOW:
                members.append(activity)
                continue

        groups.append((activity, [activity]))
        open_groups[key] = len(groups) - 1

    return groups


def _activity_visibility_filter(viewer):
    """Q expression filtering FeedActivity rows visible to `viewer`
    based on each author's per-kind feed_visibility_* setting."""
    authors_approving_me = list(UserResult.objects.filter(result_user=viewer, tag='approve').values_list('user_id', flat=True))
    authors_liking_me = list(UserResult.objects.filter(result_user=viewer, tag='like').values_list('user_id', flat=True))
    my_likes = set(UserResult.objects.filter(user=viewer, tag='like').values_list('result_user_id', flat=True))
    authors_matching_me = list(set(authors_liking_me) & my_likes)

    per_kind = [
        ('bio_updated', 'feed_visibility_bio'),
        ('photo_added', 'feed_visibility_photo'),
        ('primary_photo_changed', 'feed_visibility_photo'),
        ('question_answered', 'feed_visibility_question'),
    ]
    kind_q = Q()
    for kind, field in per_kind:
        kind_q |= Q(kind=kind) & (
            Q(**{f'user__{field}': 'all'}) |
            Q(**{f'user__{field}': 'approved'}, user_id__in=authors_approving_me) |
            Q(**{f'user__{field}': 'liked'}, user_id__in=authors_liking_me) |
            Q(**{f'user__{field}': 'matched'}, user_id__in=authors_matching_me)
        )
        # 'none' is implicitly excluded for non-viewer authors

    return Q(user_id=viewer.id) | kind_q  # author always sees own activities


FEED_PEOPLE_LIMIT = 8


def _feed_people_matching(allowed_ids, q):
    """Users among `allowed_ids` whose name or username matches the feed search `q`.

    Ranked exact username, then prefix matches, then anything containing the term, so typing
    "lucy" puts @lucy ahead of @mlucyfer.
    """
    term = q.lstrip('@').strip()
    if not term:
        return []
    name_q = (
        Q(username__icontains=term)
        | Q(first_name__icontains=term)
        | Q(last_name__icontains=term)
    )
    first, _, rest = term.partition(' ')
    if rest.strip():
        name_q |= Q(first_name__icontains=first, last_name__icontains=rest.strip())

    candidates = list(
        User.objects.filter(id__in=allowed_ids, is_banned=False, is_disabled=False)
        .filter(name_q)
        .only('id', 'username', 'first_name', 'last_name', 'profile_photo')[:200]
    )
    lowered = term.lower()

    def rank(user):
        username = (user.username or '').lower()
        full_name = f'{user.first_name or ""} {user.last_name or ""}'.strip().lower()
        if username == lowered or full_name == lowered or (user.first_name or '').lower() == lowered:
            return 0
        if username.startswith(lowered) or full_name.startswith(lowered):
            return 1
        return 2

    candidates.sort(key=lambda user: (rank(user), (user.first_name or user.username or '').lower()))
    return candidates


class FeedView(viewsets.ViewSet):
    """GET /api/feed/ — feed list. Query params:
    - audience: all|matches|approved|liked (viewer's filter)
    - q: free-text search across post body, plus authors' names and usernames. When it matches
      people, their posts and activity are included and `people` lists them (page 1 only).
    - author_id: limit posts to that person. With `q`, also include their updates and still
      return the people the search matched, so a tapped person filters the feed.
    - hashtag: filter posts by hashtag
    - page, page_size
    """
    permission_classes = [permissions.AllowAny]

    def list(self, request):
        from .serializers import PostSerializer, FeedActivitySerializer
        viewer, viewer_id = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=401)
        audience = request.query_params.get('audience') or 'all'
        if audience not in ('all', 'matches', 'approved', 'liked'):
            audience = 'all'
        q = (request.query_params.get('q') or '').strip()
        hashtag = (request.query_params.get('hashtag') or '').strip().lower().lstrip('#')
        author_id = request.query_params.get('author_id')
        try:
            page = max(1, int(request.query_params.get('page', '1')))
            page_size = max(1, min(50, int(request.query_params.get('page_size', '20'))))
        except (TypeError, ValueError):
            page, page_size = 1, 20

        audience_ids = _resolve_audience_user_ids(viewer, audience)
        if author_id:
            content_ids = list(
                User.objects.filter(id=author_id, is_banned=False, is_disabled=False).values_list('id', flat=True)
            )
        else:
            content_ids = audience_ids
        if not content_ids:
            return Response({'results': [], 'has_next': False, 'page': page, 'audience': audience, 'people': []})

        # Keep the people row after one person is selected, so another tap can switch the feed.
        matched_people = _feed_people_matching(audience_ids, q) if q else []
        matched_author_ids = [person.id for person in matched_people]

        posts_qs = Post.objects.filter(is_deleted=False, author_id__in=content_ids) \
            .filter(_post_visibility_filter(viewer)) \
            .select_related('author').prefetch_related('images', 'hashtags', 'reactions', 'comments')
        # A selected person shows every post of theirs, even when the search text is only their name.
        if q and not author_id:
            posts_qs = posts_qs.filter(Q(body__icontains=q) | Q(author_id__in=matched_author_ids))
        if hashtag:
            posts_qs = posts_qs.filter(hashtags__tag=hashtag).distinct()

        if author_id and q:
            acts_qs = (
                FeedActivity.objects.filter(user_id__in=content_ids)
                .filter(_activity_visibility_filter(viewer))
                .select_related('user')
            )
            include_activities = not hashtag
        elif author_id:
            acts_qs = FeedActivity.objects.none()
            include_activities = False
        else:
            acts_qs = (
                FeedActivity.objects.filter(user_id__in=matched_author_ids if q else content_ids)
                .filter(_activity_visibility_filter(viewer))
                .select_related('user')
            )
            # Activities carry no text to match, so a search only shows those of the people it
            # matched, and a hashtag filter (posts only) hides them entirely.
            include_activities = not hashtag and (not q or bool(matched_author_ids))

        WINDOW = page * page_size + 50
        posts = list(posts_qs.order_by('-created_at')[:WINDOW])
        acts = list(acts_qs.order_by('-created_at')[:WINDOW]) if include_activities else []
        acts = _drop_deleted_photo_activities(acts)

        # Roll same-person bursts into one entry each before paginating, so a grouped burst
        # occupies one slot rather than filling the page.
        act_groups = _group_feed_activities(acts)

        items = (
            [('post', p.created_at, p, None) for p in posts]
            + [(rep.kind, rep.created_at, rep, members) for rep, members in act_groups]
        )
        items.sort(key=lambda t: t[1], reverse=True)

        start = (page - 1) * page_size
        end = start + page_size
        page_items = items[start:end]
        has_next = len(items) > end

        ctx = {'request': request, 'viewer_id': viewer_id}
        results = []
        for kind, created_at, obj, members in page_items:
            if kind == 'post':
                results.append({'kind': 'post', 'created_at': created_at, 'post': PostSerializer(obj, context=ctx).data})
            else:
                activity = FeedActivitySerializer(obj).data
                if members and len(members) > 1:
                    activity['group_count'] = len(members)
                    activity['group_payloads'] = [
                        member.payload or {} for member in members[:FEED_GROUP_PAYLOAD_LIMIT]
                    ]
                results.append({'kind': obj.kind, 'created_at': created_at, 'activity': activity})
        _attach_question_numbers([
            payload
            for item in results if item['kind'] == 'question_answered'
            for payload in [item['activity']['payload'], *item['activity'].get('group_payloads', [])]
        ])
        people = [
            {
                'id': str(person.id),
                'username': person.username,
                'first_name': person.first_name,
                'last_name': person.last_name,
                'profile_photo': person.profile_photo,
            }
            for person in matched_people
            if person.id != viewer.id
        ][:FEED_PEOPLE_LIMIT] if page == 1 else []
        return Response({
            'results': results, 'has_next': has_next, 'page': page,
            'audience': audience, 'q': q, 'hashtag': hashtag, 'people': people,
        })

    @action(detail=False, methods=['get'], url_path='hashtags')
    def hashtags(self, request):
        """Return top hashtags (categories) by post count, restricted to posts the viewer can see."""
        viewer, _ = _resolve_viewer(request)
        if not viewer:
            return Response({'error': 'Authentication required'}, status=401)
        try:
            limit = max(1, min(50, int(request.query_params.get('limit', '20'))))
        except (TypeError, ValueError):
            limit = 20

        visible_post_ids = Post.objects.filter(is_deleted=False).filter(_post_visibility_filter(viewer)).values_list('id', flat=True)
        rows = (
            PostHashtag.objects
            .filter(post_id__in=visible_post_ids)
            .values('tag')
            .annotate(post_count=Count('id', distinct=True))
            .order_by('-post_count', 'tag')[:limit]
        )
        return Response([{'tag': r['tag'], 'count': r['post_count']} for r in rows])
