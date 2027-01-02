"""Inactive lessons: a lesson with no schedule.

Taking a lesson out of its schedule keeps the lesson, its reservations, its
attendance and its pay history. It is shown in no schedule and takes no new
reservations. Putting it into a schedule again makes it active, and two
lessons in one schedule may never overlap on the same weekday.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .layout_templates import section_ids_of_type
from .models import Club, Lesson, Reservation

INACTIVE_MESSAGE = "このレッスンは現在予約を受け付けていません。"
OVERLAP_MESSAGE = "同じ曜日・スケジュールに、時間が重なるレッスンが既にあります。"
NO_SCHEDULE_MESSAGE = "選んだスケジュールが見つかりません。"


def club_schedule_section_ids(club) -> set[int]:
    """Ids of the club's lesson schedules (page sections of type schedule)."""
    found = set()
    for value in section_ids_of_type(club.page_content, "schedule"):
        try:
            found.add(int(value))
        except (TypeError, ValueError):
            continue
    return found


def overlapping_lessons(club, section_id, weekday, start_time, end_time, exclude_id=None):
    """Lessons in this schedule that share part of this weekday time range.

    A one-day makeup whose date has already passed does not take the slot.
    """
    today = timezone.localdate()
    rows = Lesson.objects.filter(
        club=club,
        section_id=section_id,
        weekday=weekday,
        start_time__lt=end_time,
        end_time__gt=start_time,
    ).filter(
        Q(occurs_on__isnull=True) | Q(occurs_on__gte=today)
    )
    if exclude_id is not None:
        rows = rows.exclude(id=exclude_id)
    return rows


def schedule_problem(club, section_id, weekday, start_time, end_time, exclude_id=None):
    """Why a lesson cannot sit in this schedule, or None when it can."""
    if section_id not in club_schedule_section_ids(club):
        return NO_SCHEDULE_MESSAGE
    if overlapping_lessons(
        club, section_id, weekday, start_time, end_time, exclude_id
    ).exists():
        return OVERLAP_MESSAGE
    return None


def lesson_held_on(lesson, day) -> bool:
    """Whether instructor pay should count this date for the lesson.

    An active lesson counts on every date. An inactive lesson counts only on
    the days before it was made inactive.
    """
    if lesson.section_id is not None:
        return True
    stamp = lesson.inactivated_at
    if stamp is None:
        return False
    return day < timezone.localtime(stamp).date()


def future_reservation_counts(lesson) -> dict:
    """Open and paid reservations for today or later that an owner may need
    to refund or cancel before taking the lesson out of its schedule."""
    from .service_lesson_board import reservation_state

    today = timezone.localdate()
    rows = Reservation.objects.filter(
        lesson=lesson,
        is_deleted=False,
        status="paid",
        canceled=False,
        reservation_date__gte=today,
    )
    open_count = 0
    paid_count = 0
    for row in rows:
        state = reservation_state(row)
        if state == "open":
            open_count += 1
        elif state == "paid":
            paid_count += 1
    return {
        "open": open_count,
        "paid": paid_count,
        "total": open_count + paid_count,
    }


def inactivate_lesson(lesson):
    """Take the lesson out of its schedule. Nothing else is deleted."""
    if lesson.section_id is None:
        return lesson
    lesson.section_id = None
    lesson.inactivated_at = timezone.now()
    lesson.save(update_fields=["section_id", "inactivated_at"])
    return lesson


def reactivate_lesson(lesson, section_id):
    """Put an inactive lesson into a schedule. Raises ValueError with a
    message the owner can read when the schedule is wrong or the time is
    taken."""
    try:
        section_id = int(section_id)
    except (TypeError, ValueError):
        raise ValueError(NO_SCHEDULE_MESSAGE)
    with transaction.atomic():
        # One owner at a time per club, so two moves cannot both pass the
        # overlap check and then land on the same time.
        Club.objects.select_for_update().get(pk=lesson.club_id)
        problem = schedule_problem(
            lesson.club,
            section_id,
            lesson.weekday,
            lesson.start_time,
            lesson.end_time,
            exclude_id=lesson.id,
        )
        if problem:
            raise ValueError(problem)
        lesson.section_id = section_id
        lesson.inactivated_at = None
        lesson.save(update_fields=["section_id", "inactivated_at"])
    return lesson
