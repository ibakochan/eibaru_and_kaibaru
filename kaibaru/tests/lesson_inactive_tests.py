"""A lesson with no schedule is inactive; deleting one only takes it out."""
import json
from datetime import date, datetime, time, timedelta

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import CustomUser
from kaibaru.models import Club, Lesson, Reservation
from kaibaru.service_instructor_sessions import assert_lesson_date_open
from kaibaru.service_lesson_inactive import (
    club_schedule_section_ids,
    future_reservation_counts,
    lesson_held_on,
)
from kaibaru.signals import club_created_signal


PAGE = {
    "sections": {
        "6": {"id": 6, "type": "schedule", "title": "Schedule"},
        "7": {"id": 7, "type": "schedule", "title": "Schedule 2"},
        "8": {"id": 8, "type": "custom", "title": "About"},
    }
}


class InactiveLessonTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(lambda: post_save.connect(club_created_signal, sender=Club))
        self.owner = CustomUser.objects.create_user(
            username="inactiveowner", email="inactive@example.com", password="pass123"
        )
        self.club = Club.objects.create(
            subdomain="inactiveclub",
            owner=self.owner,
            expiration_date=timezone.now(),
            page_content=json.dumps(PAGE),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def lesson(self, section_id=6, weekday=0, start=(9, 0), end=(10, 0), **extra):
        return Lesson.objects.create(
            club=self.club,
            section_id=section_id,
            title="Class",
            weekday=weekday,
            start_time=time(*start),
            end_time=time(*end),
            **extra,
        )

    def reservation(self, lesson, day, **extra):
        fields = dict(
            lesson=lesson,
            club=self.club,
            reservation_type="visitor",
            status="paid",
            full_name="Guest",
            email="guest@example.com",
            reservation_date=day,
            reservation_key=f"{lesson.id}-{day.isoformat()}-{extra.get('full_name', 'g')}",
            payment_method="cash",
        )
        fields.update(extra)
        return Reservation.objects.create(**fields)

    def next_weekday(self, weekday):
        today = timezone.localdate()
        return today + timedelta(days=(weekday - today.weekday()) % 7 + 7)

    # ---- schedules -------------------------------------------------

    def test_only_schedule_sections_count(self):
        self.assertEqual(club_schedule_section_ids(self.club), {6, 7})

    # ---- deleting only inactivates ---------------------------------

    def test_delete_keeps_the_lesson_and_its_reservations(self):
        lesson = self.lesson()
        reservation = self.reservation(lesson, self.next_weekday(0))
        response = self.client.delete(f"/api/lessons/{lesson.id}/")
        self.assertEqual(response.status_code, 200, response.content)
        lesson.refresh_from_db()
        self.assertIsNone(lesson.section_id)
        self.assertIsNotNone(lesson.inactivated_at)
        self.assertFalse(lesson.is_active)
        self.assertTrue(Reservation.objects.filter(id=reservation.id).exists())
        self.assertIsNone(response.json()["section_id"])

    def test_inactive_lesson_takes_no_new_reservation(self):
        lesson = self.lesson()
        day = self.next_weekday(0)
        assert_lesson_date_open(lesson, day)
        self.client.delete(f"/api/lessons/{lesson.id}/")
        lesson.refresh_from_db()
        with self.assertRaises(ValueError) as ctx:
            assert_lesson_date_open(lesson, day)
        self.assertIn("予約を受け付けていません", str(ctx.exception))

    # ---- the warning before inactivating ---------------------------

    def test_check_counts_open_and_paid_future_reservations(self):
        lesson = self.lesson()
        day = self.next_weekday(0)
        self.reservation(lesson, day, full_name="open", payment_method="cash")
        self.reservation(
            lesson,
            day,
            full_name="paid",
            payment_method="cash",
            paid_at=timezone.now(),
        )
        self.reservation(
            lesson,
            day,
            full_name="stripe",
            payment_method="stripe",
        )
        self.reservation(
            lesson, day, full_name="canceled", canceled=True
        )
        self.reservation(
            lesson,
            timezone.localdate() - timedelta(days=3),
            full_name="past",
        )
        counts = future_reservation_counts(lesson)
        self.assertEqual(counts, {"open": 1, "paid": 2, "total": 3})
        response = self.client.get(f"/api/lessons/{lesson.id}/inactivation_check/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total"], 3)

    def test_check_is_empty_without_reservations(self):
        lesson = self.lesson()
        response = self.client.get(f"/api/lessons/{lesson.id}/inactivation_check/")
        self.assertEqual(response.json(), {"open": 0, "paid": 0, "total": 0})

    # ---- overlap rule ----------------------------------------------

    def test_inactive_lessons_never_block_each_other_or_a_new_lesson(self):
        first = self.lesson()
        second = self.lesson(section_id=7)
        self.client.delete(f"/api/lessons/{first.id}/")
        self.client.delete(f"/api/lessons/{second.id}/")
        response = self.client.post(
            "/api/lessons/",
            {
                "club_subdomain": "inactiveclub",
                "section_id": "6",
                "title": "New",
                "weekday": "0",
                "start_time": "09:00",
                "end_time": "10:00",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_reactivate_into_a_free_schedule(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        response = self.client.post(
            f"/api/lessons/{lesson.id}/reactivate/",
            {"section_id": 7},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        lesson.refresh_from_db()
        self.assertEqual(lesson.section_id, 7)
        self.assertIsNone(lesson.inactivated_at)

    def test_reactivate_is_refused_when_the_time_is_taken(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        self.lesson(start=(9, 30), end=(10, 30))
        response = self.client.post(
            f"/api/lessons/{lesson.id}/reactivate/",
            {"section_id": 6},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("section_id", response.json())
        lesson.refresh_from_db()
        self.assertIsNone(lesson.section_id)

    def test_a_past_makeup_does_not_block_the_slot(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        self.lesson(
            occurs_on=yesterday,
            weekday=yesterday.weekday(),
        )
        response = self.client.post(
            "/api/lessons/",
            {
                "club_subdomain": "inactiveclub",
                "section_id": "6",
                "title": "New",
                "weekday": str(yesterday.weekday()),
                "start_time": "09:00",
                "end_time": "10:00",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_a_future_makeup_still_blocks_the_slot(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        self.lesson(
            occurs_on=tomorrow,
            weekday=tomorrow.weekday(),
        )
        response = self.client.post(
            "/api/lessons/",
            {
                "club_subdomain": "inactiveclub",
                "section_id": "6",
                "title": "New",
                "weekday": str(tomorrow.weekday()),
                "start_time": "09:00",
                "end_time": "10:00",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_back_to_back_lessons_do_not_overlap(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        self.lesson(start=(10, 0), end=(11, 0))
        response = self.client.post(
            f"/api/lessons/{lesson.id}/reactivate/",
            {"section_id": 6},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_reactivate_into_a_section_that_is_not_a_schedule(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        for bad in (8, 99, "", None):
            with self.subTest(section=bad):
                response = self.client.post(
                    f"/api/lessons/{lesson.id}/reactivate/",
                    {"section_id": bad},
                    format="json",
                )
                self.assertEqual(response.status_code, 400, response.content)

    def test_reactivate_needs_an_inactive_lesson(self):
        lesson = self.lesson()
        response = self.client.post(
            f"/api/lessons/{lesson.id}/reactivate/",
            {"section_id": 7},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)

    # ---- moving between schedules ----------------------------------

    def test_move_to_another_schedule(self):
        lesson = self.lesson()
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"section_id": "7"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        lesson.refresh_from_db()
        self.assertEqual(lesson.section_id, 7)

    def test_move_is_refused_when_the_time_overlaps_there(self):
        lesson = self.lesson()
        self.lesson(section_id=7, start=(9, 30), end=(10, 30))
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"section_id": "7"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("section_id", response.json())
        lesson.refresh_from_db()
        self.assertEqual(lesson.section_id, 6)

    def test_move_to_a_missing_schedule_is_refused(self):
        lesson = self.lesson()
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"section_id": "99"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("section_id", response.json())

    def test_patch_cannot_clear_the_schedule(self):
        lesson = self.lesson()
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"section_id": ""},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content)
        lesson.refresh_from_db()
        self.assertEqual(lesson.section_id, 6)

    def test_editing_an_inactive_lesson_needs_no_free_time(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        self.lesson(start=(9, 0), end=(10, 0))
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"title": "Renamed"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_moving_an_inactive_lesson_through_edit_makes_it_active(self):
        lesson = self.lesson()
        self.client.delete(f"/api/lessons/{lesson.id}/")
        response = self.client.patch(
            f"/api/lessons/{lesson.id}/",
            {"section_id": "7"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        lesson.refresh_from_db()
        self.assertEqual(lesson.section_id, 7)
        self.assertIsNone(lesson.inactivated_at)

    # ---- instructor pay --------------------------------------------

    def test_pay_counts_an_inactive_lesson_only_before_it_stopped(self):
        lesson = self.lesson()
        stopped = timezone.make_aware(datetime(2026, 6, 10, 12, 0))
        Lesson.objects.filter(id=lesson.id).update(
            section_id=None, inactivated_at=stopped
        )
        lesson.refresh_from_db()
        self.assertTrue(lesson_held_on(lesson, date(2026, 6, 9)))
        self.assertFalse(lesson_held_on(lesson, date(2026, 6, 10)))
        self.assertFalse(lesson_held_on(lesson, date(2026, 6, 17)))

    def test_pay_counts_an_active_lesson_on_every_day(self):
        lesson = self.lesson()
        self.assertTrue(lesson_held_on(lesson, date(2030, 1, 1)))
