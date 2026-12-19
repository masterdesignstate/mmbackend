from django.test import TestCase
from rest_framework.test import APIClient

from api.models import Message, Notification, User, UserResult


class ResultWritesActAsSignedInUserTests(TestCase):
    """Tags and notes are written as the signed-in member, never as whoever the body names."""

    def setUp(self):
        self.client = APIClient()
        self.me = User.objects.create_user(username="me", email="me@example.com", password="pass123")
        self.them = User.objects.create_user(username="them", email="them@example.com", password="pass123")
        self.other = User.objects.create_user(username="other", email="other@example.com", password="pass123")

    def _toggle(self, body):
        return self.client.post("/api/results/toggle_tag/", body, format="json")

    def _note(self, body):
        return self.client.post("/api/results/send_note/", body, format="json")

    def test_signed_out_toggle_is_refused(self):
        response = self._toggle({"user_id": str(self.me.id), "result_user_id": str(self.them.id), "tag": "Hide"})
        self.assertIn(response.status_code, (401, 403))
        self.assertFalse(UserResult.objects.exists())

    def test_toggle_as_someone_else_is_refused(self):
        self.client.force_authenticate(self.other)
        response = self._toggle({"user_id": str(self.me.id), "result_user_id": str(self.them.id), "tag": "Hide"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserResult.objects.exists())

    def test_toggle_without_user_id_uses_the_session(self):
        self.client.force_authenticate(self.me)
        response = self._toggle({"result_user_id": str(self.them.id), "tag": "Hide"})
        self.assertEqual(response.status_code, 201)
        self.assertTrue(UserResult.objects.filter(user=self.me, result_user=self.them, tag="hide").exists())

    def test_signed_out_note_is_refused(self):
        response = self._note({"sender_id": str(self.me.id), "recipient_id": str(self.them.id), "note": "hi"})
        self.assertIn(response.status_code, (401, 403))
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(Message.objects.exists())

    def test_note_as_someone_else_is_refused(self):
        self.client.force_authenticate(self.other)
        response = self._note({"sender_id": str(self.me.id), "recipient_id": str(self.them.id), "note": "hi"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Notification.objects.exists())

    def test_note_is_sent_as_the_session_user(self):
        self.client.force_authenticate(self.me)
        response = self._note({"recipient_id": str(self.them.id), "note": "hi"})
        self.assertLess(response.status_code, 300)
        self.assertTrue(Notification.objects.filter(sender=self.me, recipient=self.them, note="hi").exists())

    def test_raw_create_needs_an_admin(self):
        self.client.force_authenticate(self.me)
        response = self.client.post("/api/results/", {
            "user": str(self.them.id), "result_user": str(self.me.id), "tag": "like",
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserResult.objects.exists())
