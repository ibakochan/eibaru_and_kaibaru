"""Unmarking an instructor also takes them off current teaching assignments."""
from datetime import time, timedelta

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import CustomUser
from kaibaru.models import (
    Club,
    Lesson,
    LessonDateStaff,
    LessonDateStaffMember,
    LessonInstructor,
    Member,
)
from kaibaru.service_instructor_sessions import set_default_instructors
from kaibaru.signals import club_created_signal


class InstructorUnmarkTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(lambda: post_save.connect(club_created_signal, sender=Club))
        self.owner = CustomUser.objects.create_user(
            username="unmarkowner",
            email="unmark@example.com",
            password="pass123",
        )
        self.club = Club.objects.create(
            owner=self.owner,
            subdomain="unmarkclub",
        )
        self.teacher = Member.objects.create(
            owner=self.owner,
            club=self.club,
            full_name="Teacher",
            is_instructor=True,
        )
        self.other = Member.objects.create(
            owner=self.owner,
            club=self.club,
            full_name="Other",
            is_instructor=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.today = timezone.localdate()

    def lesson(self, **extra):
        fields = dict(
            club=self.club,
            section_id=6,
            title="Class",
            weekday=0,
            start_time=time(9, 0),
            end_time=time(10, 0),
        )
        fields.update(extra)
        return Lesson.objects.create(**fields)

    def assign(self, lesson, *members):
        payload, message = set_default_instructors(
            lesson, [member.id for member in members]
        )
        self.assertIsNone(message)
        return payload

    def cover(self, lesson, day, member):
        staff = LessonDateStaff.objects.create(lesson=lesson, date=day)
        LessonDateStaffMember.objects.create(
            staff=staff, instructor=member, position=0
        )
        return staff

    def unmark(self, member=None):
        member = member or self.teacher
        response = self.client.patch(
            f"/api/members/{member.id}/",
            {"is_instructor": "false"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        member.refresh_from_db()
        self.assertFalse(member.is_instructor)
        return response

    def instructor_ids(self, lesson):
        return list(
            LessonInstructor.objects.filter(lesson=lesson)
            .order_by("position", "id")
            .values_list("instructor_id", flat=True)
        )

    def test_unmark_removes_club_defaults_and_weekly_lessons(self):
        weekly = self.lesson()
        inactive = self.lesson(section_id=None, title="Inactive")
        self.assign(weekly, self.teacher, self.other)
        self.assign(inactive, self.teacher)
        self.club.default_lesson_instructors.add(self.teacher, self.other)

        self.unmark()

        self.assertEqual(self.instructor_ids(weekly), [self.other.id])
        weekly.refresh_from_db()
        self.assertEqual(weekly.instructor_id, self.other.id)
        self.assertEqual(self.instructor_ids(inactive), [])
        inactive.refresh_from_db()
        self.assertIsNone(inactive.instructor_id)
        self.assertEqual(
            list(self.club.default_lesson_instructors.values_list("id", flat=True)),
            [self.other.id],
        )

    def test_unmark_removes_upcoming_makeups_and_covers_only(self):
        weekly = self.lesson()
        self.assign(weekly, self.other)
        upcoming = self.lesson(
            title="Makeup",
            occurs_on=self.today + timedelta(days=2),
            makeup_source=weekly,
            replaces_on=self.today,
        )
        past = self.lesson(
            title="Past makeup",
            occurs_on=self.today - timedelta(days=3),
            makeup_source=weekly,
            replaces_on=self.today - timedelta(days=7),
        )
        self.assign(upcoming, self.teacher)
        self.assign(past, self.teacher)
        future_cover = self.cover(weekly, self.today + timedelta(days=1), self.teacher)
        past_cover = self.cover(weekly, self.today - timedelta(days=1), self.teacher)

        self.unmark()

        self.assertEqual(self.instructor_ids(upcoming), [])
        upcoming.refresh_from_db()
        self.assertIsNone(upcoming.instructor_id)
        self.assertEqual(self.instructor_ids(past), [self.teacher.id])
        self.assertFalse(
            LessonDateStaffMember.objects.filter(
                staff=future_cover, instructor=self.teacher
            ).exists()
        )
        self.assertTrue(
            LessonDateStaffMember.objects.filter(
                staff=past_cover, instructor=self.teacher
            ).exists()
        )

    def test_keeping_instructor_leaves_assignments(self):
        weekly = self.lesson()
        self.assign(weekly, self.teacher)
        self.club.default_lesson_instructors.add(self.teacher)

        response = self.client.patch(
            f"/api/members/{self.teacher.id}/",
            {"is_instructor": "true", "full_name": "Teacher"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.instructor_ids(weekly), [self.teacher.id])
        self.assertTrue(
            self.club.default_lesson_instructors.filter(id=self.teacher.id).exists()
        )
