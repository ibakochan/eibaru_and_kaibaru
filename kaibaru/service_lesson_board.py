"""Upcoming lesson dates, reservation months, and absence months.

Each screen loads a short index first, then one month or one date.
"""

from django.db.models import Count, Q
from django.db.models.functions import ExtractMonth, ExtractYear
from django.utils import timezone

from .models import Lesson, LessonAbsence, Member, Reservation
from .service_lesson_attendance import models_absence_q


def can_view_lesson_board(user, club):
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if club.owner_id == user.id:
        return True
    from .manager_permissions import has_permission

    if has_permission(user, club, "lessons"):
        return True
    return Member.objects.filter(club=club).filter(
        Q(is_instructor=True) | Q(is_manager=True)
    ).filter(Q(user=user) | Q(owner=user)).exists()


def can_view_reservation_history(user, club):
    """Owner or any manager can open the paid/canceled list."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if club.owner_id == user.id:
        return True
    return Member.objects.filter(
        club=club, is_manager=True
    ).filter(Q(user=user) | Q(owner=user)).exists()


def reservation_state(reservation):
    if reservation.canceled:
        return "canceled"
    if reservation.no_show:
        return "no_show"
    if reservation.paid_at or (reservation.payment_method or "") == "stripe":
        return "paid"
    return "open"


def _reservation_row(reservation, user=None):
    lesson = reservation.lesson
    row = {
        "id": reservation.id,
        "date": reservation.reservation_date.isoformat(),
        "full_name": reservation.full_name or "",
        "lesson_id": reservation.lesson_id,
        "lesson_title": lesson.title if lesson else "",
        "amount": int(reservation.amount or 0),
        "payment_method": reservation.payment_method or "",
        "state": reservation_state(reservation),
    }
    if user is not None:
        from .cash_reservations import cash_state, owner_cash_flags
        from .service_reservation_refund import reservation_is_refundable

        row["cash_status"] = cash_state(reservation)
        row["platform_fee_applied"] = bool(reservation.platform_fee_applied)
        row["refunded"] = bool(reservation.refunded_at)
        row.update(owner_cash_flags(reservation, user))
        row["can_refund"] = reservation_is_refundable(reservation, user)
    return row


def lesson_upcoming(lesson):
    """Open unpaid reservations and absences from today forward, grouped by date.

    Paid, canceled, and no-show bookings belong in reservation history.
    """
    today = timezone.localdate()
    reservations = (
        Reservation.objects.filter(
            lesson=lesson,
            is_deleted=False,
            status="paid",
            reservation_date__gte=today,
            canceled=False,
            no_show=False,
            paid_at__isnull=True,
        )
        .exclude(payment_method="stripe")
        .select_related("lesson")
        .order_by("reservation_date", "id")
    )
    has_expected = lesson.expected_members.exists()
    absences = []
    if has_expected:
        absences = (
            LessonAbsence.objects.filter(date__gte=today)
            .filter(models_absence_q(lesson))
            .select_related("member", "lesson")
            .order_by("date", "id")
        )
    by_date = {}

    def bucket(day):
        key = day.isoformat()
        row = by_date.get(key)
        if row is None:
            row = {"date": key, "reservations": [], "absences": []}
            by_date[key] = row
        return row

    for reservation in reservations:
        if reservation_state(reservation) != "open":
            continue
        bucket(reservation.reservation_date)["reservations"].append(
            _reservation_row(reservation)
        )
    for absence in absences:
        bucket(absence.date)["absences"].append({
            "id": absence.id,
            "full_name": absence.member.full_name if absence.member_id else "",
            "whole_day": absence.lesson_id is None,
            "reason": absence.reason or "",
        })
    return {"dates": [by_date[key] for key in sorted(by_date)]}


def reservation_months(club):
    rows = (
        Reservation.objects.filter(club=club, is_deleted=False, status="paid")
        .annotate(year=ExtractYear("reservation_date"), month=ExtractMonth("reservation_date"))
        .values("year", "month")
        .annotate(count=Count("id"))
        .order_by("-year", "-month")
    )
    return {
        "months": [
            {"year": row["year"], "month": row["month"], "count": row["count"]}
            for row in rows
            if row["year"] and row["month"]
        ]
    }


def reservation_month(club, year, month, user=None):
    rows = (
        Reservation.objects.filter(
            club=club,
            is_deleted=False,
            status="paid",
            reservation_date__year=year,
            reservation_date__month=month,
        )
        .select_related("lesson", "club")
        .order_by("reservation_date", "id")
    )
    return {
        "reservations": [_reservation_row(row, user=user) for row in rows],
        "is_current_month": (
            timezone.localdate().year == int(year)
            and timezone.localdate().month == int(month)
        ),
    }


def absence_months(club):
    today = timezone.localdate()
    rows = (
        LessonAbsence.objects.filter(member__club=club, date__lt=today)
        .annotate(year=ExtractYear("date"), month=ExtractMonth("date"))
        .values("year", "month")
        .annotate(count=Count("id"))
        .order_by("-year", "-month")
    )
    return {
        "months": [
            {"year": row["year"], "month": row["month"], "count": row["count"]}
            for row in rows
            if row["year"] and row["month"]
        ]
    }


def absence_month(club, year, month):
    today = timezone.localdate()
    rows = (
        LessonAbsence.objects.filter(
            member__club=club,
            date__year=year,
            date__month=month,
            date__lt=today,
        )
        .select_related("member", "lesson")
        .order_by("date", "id")
    )
    return {
        "absences": [
            {
                "id": row.id,
                "date": row.date.isoformat(),
                "full_name": row.member.full_name if row.member_id else "",
                "whole_day": row.lesson_id is None,
                "lesson_title": "" if row.lesson_id is None else (row.lesson.title or ""),
                "reason": row.reason or "",
            }
            for row in rows
        ]
    }


def lesson_for_board(lesson_id):
    return (
        Lesson.objects.filter(id=lesson_id)
        .select_related("club")
        .first()
    )
