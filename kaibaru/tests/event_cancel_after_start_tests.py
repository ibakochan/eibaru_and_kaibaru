from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase
from django.utils import timezone

from kaibaru.reservation_cancel import (
    CANCEL_ALREADY_FINISHED,
    EVENT_STARTED_SELF_CANCEL,
    cancel_closed_message,
)


def _user(user_id, authenticated=True):
    return SimpleNamespace(id=user_id, is_authenticated=authenticated)


def _event_reservation(*, starts_at, owner_id=1):
    return SimpleNamespace(
        club=SimpleNamespace(owner_id=owner_id),
        event=SimpleNamespace(starts_at=starts_at),
    )


class EventCancelAfterStartTests(SimpleTestCase):
    def test_booker_can_cancel_before_start(self):
        reservation = _event_reservation(
            starts_at=timezone.now() + timedelta(hours=2)
        )
        request = SimpleNamespace(user=_user(2))

        self.assertIsNone(cancel_closed_message(request, "event", reservation))

    def test_booker_cannot_cancel_after_start(self):
        reservation = _event_reservation(
            starts_at=timezone.now() - timedelta(minutes=5)
        )
        request = SimpleNamespace(user=_user(2))

        self.assertEqual(
            cancel_closed_message(request, "event", reservation),
            EVENT_STARTED_SELF_CANCEL,
        )

    def test_guest_link_cannot_cancel_after_start(self):
        reservation = _event_reservation(
            starts_at=timezone.now() - timedelta(minutes=5)
        )
        request = SimpleNamespace(user=AnonymousUser())

        self.assertEqual(
            cancel_closed_message(request, "event", reservation),
            EVENT_STARTED_SELF_CANCEL,
        )

    def test_owner_can_cancel_after_start(self):
        reservation = _event_reservation(
            starts_at=timezone.now() - timedelta(minutes=5),
            owner_id=1,
        )
        request = SimpleNamespace(user=_user(1))

        self.assertIsNone(cancel_closed_message(request, "event", reservation))

    def test_lesson_still_uses_finished_message(self):
        reservation = SimpleNamespace(
            reservation_date=timezone.localdate() - timedelta(days=1)
        )
        request = SimpleNamespace(user=_user(2))

        self.assertEqual(
            cancel_closed_message(request, "lesson", reservation),
            CANCEL_ALREADY_FINISHED,
        )
