"""Dated lesson sessions for instructor pay (fees, substitutes, cancels)."""

from __future__ import annotations

import calendar
from datetime import date, timedelta

from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.utils import timezone

from .manager_permissions import SELF_PAYMENT_MESSAGE, manages_own_money
from .models import (
    Lesson,
    LessonDateCancel,
    LessonDateStaff,
    LessonDateStaffMember,
    LessonInstructor,
    Member,
    TeacherInvoice,
    TeacherInvoiceLesson,
)

# Schedule cards show cover teachers instead of the defaults when the cover
# date is today or within this many days ahead (inclusive).
NEAR_SUBSTITUTION_DAYS = 6


def near_lesson_substitution(lesson, *, today=None, days=NEAR_SUBSTITUTION_DAYS):
    """Soonest cover within `days` of today, or None.

    Skips dates that are also canceled. Prefetch `near_date_staffs` and
    `near_date_cancels` on the lesson to avoid per-lesson queries.
    """
    start = today or timezone.localdate()
    end = start + timedelta(days=days)

    if hasattr(lesson, "near_date_cancels"):
        canceled = {row.date for row in lesson.near_date_cancels}
    else:
        canceled = set(
            LessonDateCancel.objects.filter(
                lesson=lesson,
                date__gte=start,
                date__lte=end,
            ).values_list("date", flat=True)
        )

    if hasattr(lesson, "near_date_staffs"):
        staff_rows = list(lesson.near_date_staffs)
    else:
        staff_rows = list(
            LessonDateStaff.objects.filter(
                lesson=lesson,
                date__gte=start,
                date__lte=end,
            )
            .prefetch_related(
                Prefetch(
                    "members",
                    queryset=LessonDateStaffMember.objects.select_related(
                        "instructor"
                    ).order_by("position", "id"),
                )
            )
            .order_by("date", "id")
        )

    for row in staff_rows:
        if row.date < start or row.date > end:
            continue
        if row.date in canceled:
            continue
        instructors = [
            {
                "id": member.instructor_id,
                "full_name": member.instructor.full_name,
            }
            for member in row.members.all()
            if member.instructor_id
        ]
        return {
            "date": row.date.isoformat(),
            "instructors": instructors,
        }
    return None


def lesson_fee_yen(lesson):
    """Fee for one instructor teaching this lesson once. Empty means no fee."""
    if lesson.instructor_fee is not None:
        return int(lesson.instructor_fee)
    return None


def default_instructors(lesson):
    links = list(
        LessonInstructor.objects.filter(lesson=lesson)
        .select_related("instructor")
        .order_by("position", "id")
    )
    if links:
        return [link.instructor for link in links if link.instructor_id]
    if lesson.instructor_id and lesson.instructor:
        return [lesson.instructor]
    return []


def is_lesson_canceled(lesson, day: date) -> bool:
    return LessonDateCancel.objects.filter(lesson=lesson, date=day).exists()


def assert_lesson_date_open(lesson, day: date):
    """Raise ValueError when a booking cannot be made for this date.

    A lesson with no schedule is inactive and takes no new reservations. A
    date marked 休講 does not either.
    """
    if getattr(lesson, "section_id", None) is None:
        raise ValueError("このレッスンは現在予約を受け付けていません。")
    occurs_on = getattr(lesson, "occurs_on", None)
    if occurs_on is not None and occurs_on != day:
        raise ValueError("このレッスンはその日にはありません。")
    if is_lesson_canceled(lesson, day):
        raise ValueError("この日のレッスンは休講です。")


def instructors_for_date(lesson, day: date):
    """Who teaches on this date. None when canceled; else list (maybe empty)."""
    if is_lesson_canceled(lesson, day):
        return None
    staff = (
        LessonDateStaff.objects.filter(lesson=lesson, date=day)
        .prefetch_related(
            Prefetch(
                "members",
                queryset=LessonDateStaffMember.objects.select_related(
                    "instructor"
                ).order_by("position", "id"),
            )
        )
        .first()
    )
    if staff is not None:
        return [
            row.instructor
            for row in staff.members.all()
            if row.instructor_id and row.instructor.is_instructor
        ]
    return default_instructors(lesson)


def _month_dates(year, month, weekday):
    """All dates in the month that fall on weekday (0=Mon)."""
    days_in_month = calendar.monthrange(year, month)[1]
    return [
        date(year, month, day)
        for day in range(1, days_in_month + 1)
        if date(year, month, day).weekday() == weekday
    ]


def _applied_keys(instructor, year, month):
    rows = TeacherInvoiceLesson.objects.filter(
        invoice__instructor=instructor,
        invoice__year=year,
        invoice__month=month,
        occurrence_date__isnull=False,
        lesson_id__isnull=False,
    ).values_list("lesson_id", "occurrence_date")
    return {(lesson_id, occurrence) for lesson_id, occurrence in rows}


def _default_teachers_prefetched(lesson):
    """Default instructors from a lesson that already prefetched them."""
    links = list(lesson.lesson_instructors.all())
    if links:
        return [link.instructor for link in links if link.instructor_id]
    if lesson.instructor_id and lesson.instructor:
        return [lesson.instructor]
    return []


def sessions_for_instructor(club, instructor, year, month):
    """Dates this instructor taught in one month.

    Canceled dates, substitutes, and saved slip lines are each one query.
    """
    from .service_lesson_inactive import lesson_held_on

    year = int(year)
    month = int(month)
    today = timezone.localdate()
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    lessons = list(
        Lesson.objects.filter(club=club)
        .select_related("instructor")
        .prefetch_related("lesson_instructors__instructor")
    )
    canceled = set(
        LessonDateCancel.objects.filter(
            lesson__club=club, date__gte=start, date__lt=end
        ).values_list("lesson_id", "date")
    )
    staff_rows = (
        LessonDateStaff.objects.filter(lesson__club=club, date__gte=start, date__lt=end)
        .prefetch_related(
            Prefetch(
                "members",
                queryset=LessonDateStaffMember.objects.select_related("instructor").order_by(
                    "position", "id"
                ),
            )
        )
    )
    staff_by = {(row.lesson_id, row.date): row for row in staff_rows}
    applied = _applied_keys(instructor, year, month)
    sessions = []
    for lesson in lessons:
        fee = lesson_fee_yen(lesson)
        for day in _month_dates(year, month, lesson.weekday):
            if (
                day > today
                or (lesson.id, day) in canceled
                or not lesson_held_on(lesson, day)
            ):
                continue
            staff = staff_by.get((lesson.id, day))
            if staff is not None:
                people = [
                    link.instructor
                    for link in staff.members.all()
                    if link.instructor_id and link.instructor.is_instructor
                ]
            else:
                people = _default_teachers_prefetched(lesson)
            if not any(person.id == instructor.id for person in people):
                continue
            key = (lesson.id, day)
            sessions.append({
                "lesson_id": lesson.id,
                "lesson_title": lesson.title or "",
                "weekday": lesson.weekday,
                "start_time": lesson.start_time.strftime("%H:%M"),
                "end_time": lesson.end_time.strftime("%H:%M"),
                "date": day.isoformat(),
                "fee_yen": fee,
                "applied": key in applied,
                "canceled": False,
            })
    sessions.sort(key=lambda row: (row["date"], row["start_time"], row["lesson_id"]))
    billable = [row for row in sessions if row["fee_yen"] is not None and not row["applied"]]
    return {
        "year": year,
        "month": month,
        "instructor_id": instructor.id,
        "sessions": sessions,
        "unapplied_count": len(billable),
        "unapplied_total_yen": sum(int(row["fee_yen"]) for row in billable),
    }


def _self_block(actor, member):
    if manages_own_money(actor, member):
        return SELF_PAYMENT_MESSAGE
    return None


def _ensure_invoice(club, instructor, year, month):
    invoice = (
        TeacherInvoice.objects.filter(
            club=club,
            instructor=instructor,
            year=year,
            month=month,
            instructor_pay__isnull=True,
        )
        .order_by("id")
        .first()
    )
    if invoice:
        return invoice
    return TeacherInvoice.objects.create(
        club=club,
        instructor=instructor,
        instructor_name=instructor.full_name,
        year=year,
        month=month,
        amount=0,
    )


def _recompute_invoice_amount(invoice):
    total = (
        TeacherInvoiceLesson.objects.filter(invoice=invoice)
        .aggregate(
            dated=Sum("fee_yen"),
        )
    )
    dated = int(total["dated"] or 0)
    # Keep hand-written lines without fee_yen out of auto sum: if any dated
    # fees exist, amount is their sum; otherwise leave amount as typed.
    if TeacherInvoiceLesson.objects.filter(
        invoice=invoice, fee_yen__isnull=False
    ).exists():
        invoice.amount = dated
        invoice.save(update_fields=["amount"])
    return invoice


def apply_sessions(club, instructor, payload, actor=None):
    """Apply selected dated sessions onto that month's teacher invoice."""
    blocked = _self_block(actor, instructor)
    if blocked:
        return None, blocked
    try:
        year = int(payload.get("year"))
        month = int(payload.get("month"))
    except (TypeError, ValueError):
        return None, "年月を入力してください。"
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        return None, "年月が正しくありません。"

    raw = payload.get("sessions")
    apply_all = payload.get("apply_all") in (True, 1, "1", "true", "True")
    month_data = sessions_for_instructor(club, instructor, year, month)
    candidates = [
        row
        for row in month_data["sessions"]
        if row["fee_yen"] is not None and not row["applied"]
    ]
    if apply_all:
        selected = candidates
    else:
        if not isinstance(raw, list) or not raw:
            return None, "適用するレッスンを選んでください。"
        wanted = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                lesson_id = int(item.get("lesson_id"))
                day = date.fromisoformat(str(item.get("date"))[:10])
            except (TypeError, ValueError):
                return None, "レッスンの指定が正しくありません。"
            wanted.add((lesson_id, day.isoformat()))
        selected = [
            row
            for row in candidates
            if (row["lesson_id"], row["date"]) in wanted
        ]
        if len(selected) != len(wanted):
            return None, "選べないレッスンが含まれています。"

    if not selected:
        return None, "適用できるレッスンがありません。"

    with transaction.atomic():
        invoice = _ensure_invoice(club, instructor, year, month)
        for row in selected:
            day = date.fromisoformat(row["date"])
            lesson = Lesson.objects.filter(club=club, id=row["lesson_id"]).first()
            session_key = TeacherInvoiceLesson.make_session_key(
                row["lesson_id"], day
            )
            TeacherInvoiceLesson.objects.update_or_create(
                invoice=invoice,
                session_key=session_key,
                defaults={
                    "lesson": lesson,
                    "lesson_title": row["lesson_title"] or (
                        lesson.title if lesson else ""
                    ),
                    "occurrence_date": day,
                    "times_taught": 1,
                    "fee_yen": int(row["fee_yen"]),
                },
            )
        invoice = _recompute_invoice_amount(invoice)

    from .service_instructor_pay import _invoice_payload

    invoice = TeacherInvoice.objects.prefetch_related("lessons").get(id=invoice.id)
    return {
        "invoice": _invoice_payload(invoice),
        "month": sessions_for_instructor(club, instructor, year, month),
    }, None


def set_default_instructors(lesson, instructor_ids):
    ids = []
    for raw in instructor_ids or []:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            return None, "指導者の指定が正しくありません。"
    # Preserve order, drop dupes
    seen = set()
    ordered = []
    for pk in ids:
        if pk in seen:
            continue
        seen.add(pk)
        ordered.append(pk)
    members = list(
        Member.objects.filter(
            club=lesson.club,
            id__in=ordered,
            is_instructor=True,
        )
    )
    by_id = {member.id: member for member in members}
    if len(by_id) != len(ordered):
        return None, "指導者が見つかりません。"
    with transaction.atomic():
        LessonInstructor.objects.filter(lesson=lesson).delete()
        LessonInstructor.objects.bulk_create([
            LessonInstructor(
                lesson=lesson,
                instructor=by_id[pk],
                position=index,
            )
            for index, pk in enumerate(ordered)
        ])
        lesson.instructor = by_id[ordered[0]] if ordered else None
        lesson.save(update_fields=["instructor"])
    return [
        {"id": by_id[pk].id, "full_name": by_id[pk].full_name}
        for pk in ordered
    ], None


def _assert_lesson_weekday(lesson, day: date):
    occurs_on = getattr(lesson, "occurs_on", None)
    if occurs_on is not None:
        if occurs_on != day:
            raise ValueError("このレッスンはその日にはありません。")
        return
    if day.weekday() != int(lesson.weekday):
        raise ValueError("このレッスンがある曜日の日付を選んでください。")


def cancel_lesson_date(lesson, day: date, note=""):
    _assert_lesson_weekday(lesson, day)
    cancel, _created = LessonDateCancel.objects.update_or_create(
        lesson=lesson,
        date=day,
        defaults={"note": (note or "")[:200]},
    )
    # A canceled date should not keep a staff replacement row.
    LessonDateStaff.objects.filter(lesson=lesson, date=day).delete()
    from .service_lesson_attendance import drop_absences_for_canceled_lesson

    drop_absences_for_canceled_lesson(lesson, day)
    return {
        "lesson_id": lesson.id,
        "date": cancel.date.isoformat(),
        "canceled": True,
        "note": cancel.note,
    }


def uncancel_lesson_date(lesson, day: date):
    deleted, _ = LessonDateCancel.objects.filter(lesson=lesson, date=day).delete()
    return deleted > 0


def set_lesson_date_staff(lesson, day: date, instructor_ids, note=""):
    try:
        _assert_lesson_weekday(lesson, day)
    except ValueError as exc:
        return None, str(exc)
    if is_lesson_canceled(lesson, day):
        return None, "この日は休講です。休講を解除してから代行を設定してください。"
    ids = []
    for raw in instructor_ids or []:
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            return None, "指導者の指定が正しくありません。"
    seen = set()
    ordered = []
    for pk in ids:
        if pk in seen:
            continue
        seen.add(pk)
        ordered.append(pk)
    members = list(
        Member.objects.filter(club=lesson.club, id__in=ordered, is_instructor=True)
    )
    by_id = {member.id: member for member in members}
    if len(by_id) != len(ordered):
        return None, "指導者が見つかりません。"
    with transaction.atomic():
        staff, _created = LessonDateStaff.objects.update_or_create(
            lesson=lesson,
            date=day,
            defaults={"note": (note or "")[:200]},
        )
        LessonDateStaffMember.objects.filter(staff=staff).delete()
        LessonDateStaffMember.objects.bulk_create([
            LessonDateStaffMember(
                staff=staff,
                instructor=by_id[pk],
                position=index,
            )
            for index, pk in enumerate(ordered)
        ])
    return {
        "lesson_id": lesson.id,
        "date": day.isoformat(),
        "canceled": False,
        "note": staff.note,
        "instructors": [
            {"id": by_id[pk].id, "full_name": by_id[pk].full_name}
            for pk in ordered
        ],
    }, None


def clear_lesson_date_staff(lesson, day: date):
    deleted, _ = LessonDateStaff.objects.filter(lesson=lesson, date=day).delete()
    return deleted > 0


def lesson_date_status(lesson, day: date):
    canceled = is_lesson_canceled(lesson, day)
    staff_row = LessonDateStaff.objects.filter(lesson=lesson, date=day).first()
    if canceled:
        instructors = []
        replaced = False
    elif staff_row is not None:
        instructors = [
            {"id": m.instructor_id, "full_name": m.instructor.full_name}
            for m in LessonDateStaffMember.objects.filter(staff=staff_row)
            .select_related("instructor")
            .order_by("position", "id")
        ]
        replaced = True
    else:
        instructors = [
            {"id": member.id, "full_name": member.full_name}
            for member in default_instructors(lesson)
        ]
        replaced = False
    return {
        "lesson_id": lesson.id,
        "date": day.isoformat(),
        "canceled": canceled,
        "replaced": replaced,
        "instructors": instructors,
        "fee_yen": lesson_fee_yen(lesson),
    }


def _cancel_payload(row, makeups):
    makeup = makeups.get(row.date)
    payload = {
        "date": row.date.isoformat(),
        "note": row.note or "",
        "rescheduled": makeup is not None,
    }
    if makeup is not None and makeup.occurs_on:
        payload["makeup_lesson_id"] = makeup.id
        payload["makeup_date"] = makeup.occurs_on.isoformat()
        payload["makeup_start"] = makeup.start_time.strftime("%H:%M")
        payload["makeup_end"] = makeup.end_time.strftime("%H:%M")
    return payload


def list_lesson_date_overrides(lesson, *, from_day=None):
    """Upcoming (or from_day onward) substitutions and cancels for one lesson."""
    start = from_day or timezone.localdate()
    makeups = {
        row.replaces_on: row
        for row in Lesson.objects.filter(
            makeup_source=lesson,
            replaces_on__isnull=False,
        )
    }
    cancel_rows = LessonDateCancel.objects.filter(lesson=lesson).order_by("date", "id")
    cancels = [
        _cancel_payload(row, makeups)
        for row in cancel_rows
        if row.date >= start
    ]
    all_cancels = [_cancel_payload(row, makeups) for row in cancel_rows]
    staff_rows = (
        LessonDateStaff.objects.filter(lesson=lesson, date__gte=start)
        .prefetch_related(
            Prefetch(
                "members",
                queryset=LessonDateStaffMember.objects.select_related(
                    "instructor"
                ).order_by("position", "id"),
            )
        )
        .order_by("date", "id")
    )
    substitutions = []
    for row in staff_rows:
        substitutions.append({
            "date": row.date.isoformat(),
            "note": row.note or "",
            "instructors": [
                {"id": member.instructor_id, "full_name": member.instructor.full_name}
                for member in row.members.all()
                if member.instructor_id
            ],
        })
    defaults = [
        {"id": member.id, "full_name": member.full_name}
        for member in default_instructors(lesson)
    ]
    return {
        "lesson_id": lesson.id,
        "weekday": int(lesson.weekday),
        "defaults": defaults,
        "substitutions": substitutions,
        "cancels": cancels,
        "all_cancels": all_cancels,
        "start_time": lesson.start_time.strftime("%H:%M"),
        "end_time": lesson.end_time.strftime("%H:%M"),
    }


def list_upcoming_cancels(club, *, days=30):
    """Canceled lesson dates from today through days ahead (inclusive).

    Groups by date. ``full_day`` is true when every scheduled lesson that day
    is canceled. ``shared_note`` is set when full_day and every cancel note
    matches exactly (including empty).
    """
    from .service_lesson_inactive import lesson_held_on

    today = timezone.localdate()
    end = today.fromordinal(today.toordinal() + max(0, int(days)))
    rows = list(
        LessonDateCancel.objects.filter(
            lesson__club=club,
            lesson__section_id__isnull=False,
            date__gte=today,
            date__lte=end,
        )
        .select_related("lesson")
        .order_by("date", "lesson__start_time", "lesson_id")
    )
    cancels = [
        {
            "lesson_id": row.lesson_id,
            "lesson_title": row.lesson.title,
            "date": row.date.isoformat(),
            "start_time": row.lesson.start_time.strftime("%H:%M"),
            "end_time": row.lesson.end_time.strftime("%H:%M"),
            "note": row.note or "",
        }
        for row in rows
    ]
    if not rows:
        return {"cancels": [], "groups": []}

    lessons = list(
        Lesson.objects.filter(club=club, section_id__isnull=False)
    )
    by_date = {}
    for row in rows:
        by_date.setdefault(row.date, []).append(row)

    groups = []
    for day in sorted(by_date.keys()):
        canceled_rows = by_date[day]
        canceled_ids = {row.lesson_id for row in canceled_rows}
        scheduled_ids = set()
        for lesson in lessons:
            occurs_on = getattr(lesson, "occurs_on", None)
            if occurs_on is not None:
                if occurs_on != day:
                    continue
            elif day.weekday() != int(lesson.weekday):
                continue
            if not lesson_held_on(lesson, day):
                continue
            scheduled_ids.add(lesson.id)
        full_day = bool(scheduled_ids) and scheduled_ids <= canceled_ids
        notes = [row.note or "" for row in canceled_rows]
        shared_note = notes[0] if full_day and notes and all(
            note == notes[0] for note in notes
        ) else None
        groups.append({
            "date": day.isoformat(),
            "full_day": full_day,
            "shared_note": shared_note,
            "scheduled_count": len(scheduled_ids),
            "lessons": [
                {
                    "lesson_id": row.lesson_id,
                    "lesson_title": row.lesson.title,
                    "date": day.isoformat(),
                    "start_time": row.lesson.start_time.strftime("%H:%M"),
                    "end_time": row.lesson.end_time.strftime("%H:%M"),
                    "note": row.note or "",
                }
                for row in canceled_rows
            ],
        })
    return {"cancels": cancels, "groups": groups}


def instructor_week_entries(club, instructor, week_start: date):
    """Mon–Sun week of lessons this instructor teaches or covers."""
    from .service_lesson_inactive import lesson_held_on

    if week_start.weekday() != 0:
        week_start = week_start.fromordinal(
            week_start.toordinal() - week_start.weekday()
        )
    week_end = week_start.fromordinal(week_start.toordinal() + 6)
    lessons = list(
        Lesson.objects.filter(club=club, section_id__isnull=False)
        .select_related("instructor")
        .prefetch_related("lesson_instructors__instructor")
    )
    canceled = {
        (lesson_id, day)
        for lesson_id, day in LessonDateCancel.objects.filter(
            lesson__club=club, date__gte=week_start, date__lte=week_end
        ).values_list("lesson_id", "date")
    }
    staff_by_key = {}
    for staff in LessonDateStaff.objects.filter(
        lesson__club=club, date__gte=week_start, date__lte=week_end
    ).prefetch_related(
        Prefetch(
            "members",
            queryset=LessonDateStaffMember.objects.select_related("instructor").order_by(
                "position", "id"
            ),
        )
    ):
        staff_by_key[(staff.lesson_id, staff.date)] = [
            row.instructor
            for row in staff.members.all()
            if row.instructor_id
        ]

    entries = []
    day = week_start
    while day <= week_end:
        for lesson in lessons:
            occurs_on = getattr(lesson, "occurs_on", None)
            if occurs_on is not None:
                if occurs_on != day:
                    continue
            elif day.weekday() != int(lesson.weekday):
                continue
            if not lesson_held_on(lesson, day):
                continue
            defaults = _default_teachers_prefetched(lesson)
            default_ids = {member.id for member in defaults}
            is_default = instructor.id in default_ids
            staff = staff_by_key.get((lesson.id, day))
            is_canceled = (lesson.id, day) in canceled
            if staff is not None:
                cover_ids = {member.id for member in staff}
                is_cover = instructor.id in cover_ids
                replaced_away = is_default and not is_cover
            else:
                is_cover = False
                replaced_away = False
            # Show if default teacher (even when canceled/covered) or covering.
            if not is_default and not is_cover:
                continue
            if is_canceled:
                kind = "canceled"
            elif replaced_away:
                kind = "replaced"
            elif is_cover and not is_default:
                kind = "covering"
            else:
                kind = "usual"
            entries.append({
                "lesson_id": lesson.id,
                "title": lesson.title,
                "date": day.isoformat(),
                "weekday": day.weekday(),
                "start_time": lesson.start_time.strftime("%H:%M"),
                "end_time": lesson.end_time.strftime("%H:%M"),
                "kind": kind,
                "teachers": [
                    {"id": member.id, "full_name": member.full_name}
                    for member in (
                        staff if staff is not None else defaults
                    )
                ],
            })
        day = day.fromordinal(day.toordinal() + 1)

    entries.sort(key=lambda row: (row["date"], row["start_time"], row["lesson_id"]))
    return {
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "instructor_id": instructor.id,
        "instructor_name": instructor.full_name,
        "entries": entries,
    }


def drop_live_instructor_assignments(member, *, today=None):
    """Remove this person from current teaching assignments.

    Club defaults, weekly and inactive lessons, makeups dated today or
    later, and cover dates dated today or later. Past makeups and past
    cover dates stay as history.
    """
    club = getattr(member, "club", None)
    if club is None or not member.id:
        return
    today = today or timezone.localdate()
    club.default_lesson_instructors.remove(member)

    lesson_ids = set(
        LessonInstructor.objects.filter(
            instructor=member,
            lesson__club=club,
        ).values_list("lesson_id", flat=True)
    )
    lesson_ids.update(
        Lesson.objects.filter(club=club, instructor=member).values_list("id", flat=True)
    )
    lessons = Lesson.objects.filter(id__in=lesson_ids).filter(
        Q(occurs_on__isnull=True) | Q(occurs_on__gte=today)
    )
    for lesson in lessons:
        LessonInstructor.objects.filter(lesson=lesson, instructor=member).delete()
        remaining = list(
            LessonInstructor.objects.filter(lesson=lesson)
            .order_by("position", "id")
            .values_list("instructor_id", flat=True)
        )
        if lesson.instructor_id == member.id:
            lesson.instructor_id = remaining[0] if remaining else None
            lesson.save(update_fields=["instructor"])

    LessonDateStaffMember.objects.filter(
        instructor=member,
        staff__lesson__club=club,
        staff__date__gte=today,
    ).delete()


def sync_legacy_instructor_links(club=None):
    """Copy Lesson.instructor into LessonInstructor where missing."""
    qs = Lesson.objects.filter(instructor__isnull=False)
    if club is not None:
        qs = qs.filter(club=club)
    created = 0
    for lesson in qs.iterator():
        if LessonInstructor.objects.filter(lesson=lesson).exists():
            continue
        LessonInstructor.objects.create(
            lesson=lesson,
            instructor=lesson.instructor,
            position=0,
        )
        created += 1
    return created
