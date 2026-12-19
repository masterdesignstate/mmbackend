import json

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from . import mandatory_questions as mq
from .models import Compatibility, Question, QuestionAnswer, User, UserAnswer, UserRequiredQuestion, UserResult


class ResultsAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Question.objects.update(is_mandatory=False)
        cls.viewer = User.objects.create_user('viewer', email='viewer@example.com', age=28, live='Austin')
        cls.owner = User.objects.create_user('candidate', email='candidate@example.com', age=30, live='Leander')
        cls.comp = Compatibility.objects.create(
            user1=cls.owner, user2=cls.viewer, overall_compatibility=80,
            compatible_with_me=60, im_compatible_with=92,
            required_overall_compatibility=70, required_compatible_with_me=55, required_im_compatible_with=89,
        )
        cls.question = Question.objects.create(
            question_number=mq.POLITICS, question_name='Politics', text='Politics', is_approved=True,
        )
        for index in range(1, 6):
            QuestionAnswer.objects.create(question=cls.question, value=str(index), answer_text=str(index), order=index)
        cls.viewer_answer = UserAnswer.objects.create(
            user=cls.viewer, question=cls.question, me_answer=3, looking_for_answer=3, looking_for_importance=5,
        )
        cls.owner_answer = UserAnswer.objects.create(
            user=cls.owner, question=cls.question, me_answer=5, looking_for_answer=4, looking_for_importance=2,
        )

    def setUp(self):
        cache.clear()
        self.client.force_login(self.viewer)

    def results(self, **query):
        response = self.client.get('/api/users/compatible/', query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['results']

    def access_response(self, profile=None, grant=None):
        target = profile or self.owner
        headers = {'HTTP_X_RESULTS_SEARCH_GRANT': grant} if grant else {}
        response = self.client.get(f'/api/users/{target.id}/profile_access/', **headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        body = response.json()
        self.assertEqual(body['available'], body['reason'] is None)
        return body

    def access(self, profile=None, grant=None):
        return self.access_response(profile, grant)['available']

    def reason(self, profile=None, grant=None):
        return self.access_response(profile, grant)['reason']

    def test_unavailable_profiles_say_why(self):
        self.assertIsNone(self.reason())
        UserAnswer.objects.filter(pk=self.owner_answer.pk).update(excluded_answer_values=[3])
        self.assertEqual(self.reason(), 'no_match')
        UserAnswer.objects.filter(pk=self.owner_answer.pk).update(excluded_answer_values=[])
        UserAnswer.objects.filter(pk=self.viewer_answer.pk).update(excluded_answer_values=[5])
        self.assertEqual(self.reason(), 'no_match')
        UserAnswer.objects.filter(pk=self.viewer_answer.pk).update(excluded_answer_values=[])
        User.objects.filter(pk=self.owner.pk).update(is_disabled=True)
        self.assertEqual(self.reason(), 'inactive')
        User.objects.filter(pk=self.owner.pk).update(is_disabled=False)

        self.opt_in_owner()
        match, = self.results(search='candidate', search_field='username')
        UserResult.objects.create(user=self.owner, result_user=self.viewer, tag='hide')
        self.assertEqual(self.reason(grant=match['profile_search_grant']), 'hidden')

    def opt_in_owner(self):
        self.client.force_login(self.owner)
        url = '/api/users/excluded_search_preference/'
        self.assertFalse(self.client.get(url).json()['allow_excluded_search'])
        response = self.client.put(url, {'allow_excluded_search': True}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.client.force_login(self.viewer)

    def test_owner_opt_in_search_and_live_revocation(self):
        self.assertTrue(self.access())
        UserAnswer.objects.filter(pk=self.owner_answer.pk).update(excluded_answer_values=[3])
        self.assertFalse(self.access())
        self.assertEqual(self.results(search='candidate', search_field='username'), [])

        self.opt_in_owner()
        self.assertFalse(self.access())
        self.assertEqual(self.results(), [])
        self.assertEqual(self.results(search=' ', search_field='username'), [])
        self.assertEqual(self.results(search='different', search_field='username'), [])
        match, = self.results(search='candidate', search_field='username')
        self.assertTrue(self.access(grant=match['profile_search_grant']))
        self.assertFalse(self.access(grant=match['profile_search_grant'] + 'altered'))

        self.client.force_login(self.owner)
        reverse_match, = self.results(search='viewer', search_field='username')
        self.assertEqual(reverse_match['user']['id'], str(self.viewer.id))
        User.objects.filter(pk=self.owner.pk).update(allow_excluded_search=False)
        self.client.force_login(self.viewer)
        self.assertFalse(self.access(grant=match['profile_search_grant']))

    def test_explicit_search_bypasses_match_filters_and_keeps_account_and_hide_rules(self):
        UserAnswer.objects.filter(pk=self.viewer_answer.pk).update(excluded_answer_values=[5])
        User.objects.filter(pk=self.viewer.pk).update(
            importance_exclusion_values=[2], results_filters={'distance': {'min': 1, 'max': 5}},
        )
        self.opt_in_owner()

        search = {
            'search': 'candidate', 'search_field': 'username', 'min_age': 40, 'max_distance': 5,
            'compatibility_ranges': json.dumps({'overall': {'min': 95, 'max': 100}}),
        }
        match, = self.results(**search)
        self.assertTrue(self.access(grant=match['profile_search_grant']))
        self.assertFalse(self.access())

        # Viewer hid them: gone from search unless the viewer filters by the Hidden tag.
        UserResult.objects.create(user=self.viewer, result_user=self.owner, tag='hide')
        self.assertEqual(self.results(**search), [])
        hidden_match, = self.results(**search, tags='Hidden')
        self.assertTrue(self.access(grant=hidden_match['profile_search_grant']))
        UserResult.objects.all().delete()
        self.assertEqual([r['user']['id'] for r in self.results(**search, tags='Hidden')], [])

        # They hid the viewer: never searchable, not even with the Hidden tag, and an older
        # grant no longer opens the profile.
        UserResult.objects.create(user=self.owner, result_user=self.viewer, tag='hide')
        self.assertEqual(self.results(**search), [])
        self.assertEqual(self.results(**search, tags='Hidden'), [])
        self.assertFalse(self.access(grant=match['profile_search_grant']))
        UserResult.objects.all().delete()
        for state in ('is_banned', 'is_disabled'):
            with self.subTest(state=state):
                User.objects.filter(pk=self.owner.pk).update(**{state: True})
                self.assertEqual(self.results(**search), [])
                self.assertFalse(self.access(grant=match['profile_search_grant']))
                User.objects.filter(pk=self.owner.pk).update(**{state: False})

    def test_preferences_and_grants_require_the_authenticated_viewer(self):
        self.opt_in_owner()
        anonymous = APIClient()
        endpoint = '/api/users/excluded_search_preference/'
        self.assertEqual(anonymous.put(endpoint, {'user_id': str(self.owner.id), 'allow_excluded_search': False}, format='json').status_code, 401)
        UserAnswer.objects.filter(pk=self.viewer_answer.pk).update(excluded_answer_values=[5])
        response = anonymous.get('/api/users/compatible/', {
            'user_id': str(self.viewer.id), 'search': 'candidate', 'search_field': 'username',
        })
        self.assertEqual(response.json()['results'], [])

        match, = self.results(search='candidate', search_field='username')
        one_more = User.objects.create_user('different-viewer', email='different@example.com', age=22)
        User.objects.filter(pk=self.owner.pk).update(results_filters={'age': {'min': 26, 'max': 80}})
        self.client.force_login(one_more)
        self.assertFalse(self.access(grant=match['profile_search_grant']))

    def test_combined_ranges_use_directional_fields_before_pagination(self):
        Compatibility.objects.filter(pk=self.comp.pk).update(compatible_with_me=45)
        ranges = {'overall': {'min': 75, 'max': 85}, 'compatible_with_me': {'min': 90, 'max': 100}, 'im_compatible_with': {'min': 40, 'max': 50}}
        response = self.client.get('/api/users/compatible/', {
            'compatibility_type': 'im_compatible_with', 'compatibility_ranges': json.dumps(ranges), 'page_size': 1,
        })
        self.assertEqual(response.json()['total_count'], 1, response.content)
        self.assertEqual(response.json()['results'][0]['user']['id'], str(self.owner.id))
        ranges['im_compatible_with']['min'] = 46
        self.assertEqual(self.results(compatibility_ranges=json.dumps(ranges)), [])
        self.assertEqual(len(self.results(compatibility_type='compatible_with_me', min_compatibility=90)), 1)

        User.objects.filter(pk=self.owner.pk).update(results_filters={'compatibilityRanges': ranges})
        self.assertFalse(self.access())
        self.assertEqual(self.results(), [])

    def test_required_ranges_are_checked_independently_on_results_and_profile(self):
        UserRequiredQuestion.objects.create(user=self.viewer, question=self.question)
        UserRequiredQuestion.objects.create(user=self.owner, question=self.question)
        ranges = {'overall': {'min': 68, 'max': 72}, 'compatible_with_me': {'min': 85, 'max': 90}}
        filters = {'requiredOnly': True, 'compatibilityRanges': ranges}
        User.objects.filter(pk=self.viewer.pk).update(results_filters=filters)

        self.assertEqual(len(self.results(required_only=True, compatibility_ranges=json.dumps(ranges))), 1)
        self.assertTrue(self.access())
        ranges['compatible_with_me']['min'] = 90
        User.objects.filter(pk=self.viewer.pk).update(results_filters=filters)
        self.assertEqual(self.results(required_only=True, compatibility_ranges=json.dumps(ranges)), [])
        self.assertFalse(self.access())

    def test_filter_apply_clears_exclusions_atomically_and_preserves_legacy_ranges(self):
        UserAnswer.objects.filter(pk=self.viewer_answer.pk).update(excluded_answer_values=[5])
        url = '/api/users/results_filters/'
        payload = {
            'filters': {'compatibilityType': 'compatible_with_me', 'compatibility': {'min': 70, 'max': 95}},
            'answer_exclusions': {str(self.viewer_answer.pk): [], str(self.owner_answer.pk): []},
        }
        bad = self.client.put(url, payload, content_type='application/json')
        self.assertEqual(bad.status_code, 400, bad.content)
        self.viewer_answer.refresh_from_db()
        self.assertEqual(self.viewer_answer.excluded_answer_values, [5])

        del payload['answer_exclusions'][str(self.owner_answer.pk)]
        good = self.client.put(url, payload, content_type='application/json')
        self.assertEqual(good.status_code, 200, good.content)
        self.assertEqual(good.json()['filters']['compatibilityRanges'], {
            'overall': {'min': 0, 'max': 100},
            'compatible_with_me': {'min': 70, 'max': 95},
            'im_compatible_with': {'min': 0, 'max': 100},
        })
        self.viewer_answer.refresh_from_db()
        self.assertEqual(self.viewer_answer.excluded_answer_values, [])


class OnboardingConsentTests(TestCase):
    def test_initial_details_require_explicit_consent_and_preserve_its_timestamp(self):
        user = User.objects.create_user('new@example.com', email='new@example.com')
        client = APIClient()
        payload = {
            'user_id': str(user.id), 'full_name': 'New Member', 'username': 'newmember',
            'date_of_birth': '1995-01-01', 'from': 'Austin', 'live': 'Austin',
        }
        url = '/api/auth/personal-details/'
        for value in (None, False, 'true'):
            with self.subTest(value=value):
                response = client.post(url, {**payload, 'accept_terms_and_privacy': value}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        response = client.post(url, {**payload, 'accept_terms_and_privacy': True}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        user.refresh_from_db()
        accepted_at = user.terms_and_privacy_accepted_at
        self.assertIsNotNone(accepted_at)

        response = client.post(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        user.refresh_from_db()
        self.assertEqual(user.terms_and_privacy_accepted_at, accepted_at)

    def test_admin_can_switch_and_restore_the_session(self):
        admin = User.objects.create_user('results-admin', email='results-admin@example.com', is_admin=True)
        member = User.objects.create_user('results-member', email='results-member@example.com', allow_excluded_search=True)
        client = APIClient()
        payload = {'admin_user_id': str(admin.id), 'target_user_id': str(member.id)}
        self.assertEqual(client.post('/api/auth/impostor-login/', payload, format='json').status_code, 403)
        client.force_login(admin)
        self.assertEqual(client.post('/api/auth/impostor-login/', payload, format='json').status_code, 200)
        self.assertTrue(client.get('/api/users/excluded_search_preference/').json()['allow_excluded_search'])
        self.assertEqual(client.post('/api/auth/impostor-exit/', payload, format='json').status_code, 200)
        self.assertFalse(client.get('/api/users/excluded_search_preference/').json()['allow_excluded_search'])

    def test_logout_ends_the_session(self):
        user = User.objects.create_user('signed-in', email='signed-in@example.com')
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(user)
        token = client.get('/api/auth/csrf/').json()['csrf_token']
        response = client.post('/api/auth/logout/', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(client.get('/api/users/excluded_search_preference/').status_code, 401)
