from importlib import import_module

from django.apps import apps
from django.test import TestCase
from rest_framework.test import APIClient

from api.models import User, UserResult

URL = "/api/results/claim_match_celebration/"


class MatchCelebrationTests(TestCase):
    """The match pop-up shows once per match per member, whichever browser they use."""

    def setUp(self):
        self.me, self.them, self.other = (
            User.objects.create_user(username=n, email=f"{n}@example.com", password="pass123", first_name=n.title())
            for n in ("me", "them", "other")
        )

    def _like(self, user, target):
        return UserResult.objects.create(user=user, result_user=target, tag="like")

    def _claim(self, user=None, **body):
        client = APIClient()  # a fresh client each time stands in for another browser
        client.force_authenticate(user or self.me)
        response = client.post(URL, body, format="json")
        self.assertEqual(response.status_code, 200)
        return response.data["match"]

    def test_shown_once_across_browsers_and_once_for_each_side(self):
        self._like(self.me, self.them)
        self._like(self.them, self.me)
        self.assertEqual(self._claim()["id"], str(self.them.id))
        self.assertIsNone(self._claim())
        self.assertIsNone(self._claim(result_user_id=str(self.them.id)))
        self.assertEqual(self._claim(self.them)["id"], str(self.me.id))
        self.assertIsNone(self._claim(self.them))

    def test_one_sided_likes_are_not_matches(self):
        self._like(self.them, self.me)
        self._like(self.other, self.them)  # someone else's like must not count as mine
        self._like(self.me, self.other)
        self.assertIsNone(self._claim())

    def test_each_match_is_shown_and_can_be_asked_for_by_person(self):
        for person in (self.them, self.other):
            self._like(self.me, person)
            self._like(person, self.me)
        self.assertEqual(self._claim(result_user_id=str(self.them.id))["id"], str(self.them.id))
        self.assertEqual(self._claim()["id"], str(self.other.id))
        self.assertIsNone(self._claim())

    def test_matching_again_after_either_side_unmatched_is_new(self):
        mine, theirs = self._like(self.me, self.them), self._like(self.them, self.me)
        self.assertIsNotNone(self._claim())
        theirs.delete()
        self.assertIsNone(self._claim())
        self._like(self.them, self.me)
        self.assertIsNotNone(self._claim())
        mine.delete()
        self._like(self.me, self.them)
        self.assertIsNotNone(self._claim())
        self.assertIsNone(self._claim())

    def test_disabled_people_are_skipped(self):
        self._like(self.me, self.them)
        self._like(self.them, self.me)
        User.objects.filter(id=self.them.id).update(is_disabled=True)
        self.assertIsNone(self._claim())

    def test_impostor_session_does_not_use_up_the_popup(self):
        self._like(self.me, self.them)
        self._like(self.them, self.me)
        client = APIClient()
        client.force_login(self.me)
        session = client.session
        session["impostor_admin_user_id"] = str(self.other.id)
        session.save()
        self.assertIsNone(client.post(URL, {}, format="json").data["match"])
        self.assertIsNotNone(self._claim())

    def test_refuses_signed_out_other_users_and_bad_ids(self):
        client = APIClient()
        self.assertIn(client.post(URL, {}, format="json").status_code, (401, 403))
        client.force_authenticate(self.other)
        self.assertEqual(client.post(URL, {"user_id": str(self.me.id)}, format="json").status_code, 403)
        self.assertEqual(client.post(URL, {"result_user_id": "nope"}, format="json").status_code, 400)

    def test_backfill_marks_only_existing_matches_seen(self):
        self._like(self.me, self.them)
        self._like(self.them, self.me)
        pending = self._like(self.me, self.other)
        import_module("api.migrations.0090_userresult_match_seen_at").mark_existing_matches_seen(apps, None)
        self.assertIsNone(self._claim())
        pending.refresh_from_db()
        self.assertIsNone(pending.match_seen_at)
        self._like(self.other, self.me)
        self.assertEqual(self._claim()["id"], str(self.other.id))
