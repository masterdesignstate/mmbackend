from django.test import TestCase
from rest_framework.test import APIClient

from api.models import Notification, User, UserResult


class HideWithdrawsTheirLikeTests(TestCase):
    """Hiding or unapproving someone withdraws their like on you, and never creates one."""

    def setUp(self):
        self.client = APIClient()
        self.me = User.objects.create_user(username="me", email="me@example.com", password="pass123")
        self.them = User.objects.create_user(username="them", email="them@example.com", password="pass123")
        self.client.force_authenticate(self.me)

    def _toggle(self, tag):
        return self.client.post("/api/results/toggle_tag/", {
            "user_id": str(self.me.id), "result_user_id": str(self.them.id), "tag": tag,
        }, format="json")

    def _their_like(self):
        return UserResult.objects.filter(user=self.them, result_user=self.me, tag="like")

    def test_hiding_someone_who_never_liked_you_creates_no_like(self):
        self.assertEqual(self._toggle("Hide").status_code, 201)
        self.assertFalse(self._their_like().exists())
        self.assertFalse(Notification.objects.filter(recipient=self.me).exists())

    def test_hiding_someone_removes_their_like(self):
        UserResult.objects.create(user=self.them, result_user=self.me, tag="like")
        self._toggle("Hide")
        self.assertFalse(self._their_like().exists())

    def test_unapproving_removes_their_like_and_never_adds_one(self):
        UserResult.objects.create(user=self.me, result_user=self.them, tag="approve")
        UserResult.objects.create(user=self.them, result_user=self.me, tag="like")
        self.assertEqual(self._toggle("Approve").json()["action"], "removed")
        self.assertFalse(self._their_like().exists())

        UserResult.objects.create(user=self.me, result_user=self.them, tag="approve")
        self._toggle("Approve")
        self.assertFalse(self._their_like().exists())

    def test_unhiding_leaves_their_like_alone(self):
        UserResult.objects.create(user=self.me, result_user=self.them, tag="hide")
        UserResult.objects.create(user=self.them, result_user=self.me, tag="like")
        self.assertEqual(self._toggle("Hide").json()["action"], "removed")
        self.assertTrue(self._their_like().exists())
