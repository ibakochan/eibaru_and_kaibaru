"""Self check-in, expected rosters, absences, and one-time makeup lessons."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from .models import Lesson, LessonAbsence, LessonDateCancel, LessonTardy, Member, Participation
from .service_instructor_sessions import is_lesson_canceled


def _ids(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        parts = [part for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = [raw]
    parsed = []
    for value in parts:
        if value in (None, ""):
            continue
        parsed.append(int(value))
    return parsed


def sync_expected_members(lesson, raw_ids):
    ids = _ids(raw_ids)
    members = list(Member.objects.filter(id__in=ids, club_id=lesson.club_id, is_worker=False))
    if len(members) != len(set(ids)):
        raise ValueError("このクラブの会員から選んでください。")
    lesson.expected_members.set(members)
    return [member.id for member in members]


def _account_members(user, club):
    if not user or not user.is_authenticated:
        return Member.objects.none()
    return Member.objects.filter(club=club, is_worker=False).filter(
        models_q(user)
    )


def models_q(user):
    from django.db.models import Q

    return Q(user=user) | Q(owner=user)


def member_can_manage(user, member) -> bool:
    if not user or not user.is_authenticated:
        return False
    return member.user_id == user.id or member.owner_id == user.id


def _on_member_account(user, member) -> bool:
    return user.id == member.user_id or user.id == member.owner_id


def _staff_member(user, club, *, instructor=False, manager=False):
    from django.db.models import Q

    role = {}
    if instructor:
        role["is_instructor"] = True
    if manager:
        role["is_manager"] = True
    return Member.objects.filter(club=club, **role).filter(
        Q(user=user) | Q(owner=user)
    ).exists()


def can_record_absence(user, member) -> bool:
    """A teacher, manager, or the club owner can file an absence for a student."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    club = member.club
    if club.owner_id == user.id:
        return True
    if _staff_member(user, club, manager=True):
        return True
    return _staff_member(user, club, instructor=True)


def can_file_absence(user, member) -> bool:
    """The member's own account can file, and so can staff."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if _on_member_account(user, member):
        return True
    return can_record_absence(user, member)


def _account_has_role(user, club_id, *, instructor=False, manager=False) -> bool:
    from django.db.models import Q

    role = {}
    if instructor:
        role["is_instructor"] = True
    if manager:
        role["is_manager"] = True
    return Member.objects.filter(club_id=club_id, **role).filter(
        Q(user_id=user.id) | Q(owner_id=user.id)
    ).exists()


def can_manage_tardy(user, member) -> bool:
    """A teacher, manager, or the club owner can record a late arrival.

    Someone can also record one for a member on their own account when that
    account has at least one instructor, or a manager.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    club_id = member.club_id
    on_account = user.id == member.user_id or user.id == member.owner_id
    has_instructor = _account_has_role(user, club_id, instructor=True)
    has_manager = _account_has_role(user, club_id, manager=True)
    if on_account:
        return has_instructor or has_manager
    if member.club.owner_id == user.id or has_manager or has_instructor:
        return True
    return False


def can_undo_absence(user, member) -> bool:
    """Today and later absences can be removed by a teacher, manager, or the club owner.

    The member's own account cannot, including when that account's main member
    or a submember is a teacher, a manager, or the club owner.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if _on_member_account(user, member):
        return False
    return can_record_absence(user, member)


ABSENCE_UNDO_DENIED = (
    "この欠席を取り消せるのは、この会員とは別のアカウントの指導者、管理人、またはクラブオーナーです。"
)


def lesson_is_open_for_checkin(lesson, now):
    if lesson.occurs_on and lesson.occurs_on != now.date():
        return False
    if not lesson.occurs_on and lesson.weekday != now.weekday():
        return False
    if is_lesson_canceled(lesson, now.date()):
        return False
    club = lesson.club
    start = datetime.combine(now.date(), lesson.start_time)
    if timezone.is_naive(now):
        current = now
    else:
        current = timezone.localtime(now).replace(tzinfo=None)
        start = datetime.combine(timezone.localtime(now).date(), lesson.start_time)
    before = int(club.attendance_qr_minutes_before or 0)
    after = int(club.attendance_qr_minutes_after or 0)
    return (start - timedelta(minutes=before)) <= current <= (start + timedelta(minutes=after))


def open_checkin_lessons(club, now=None):
    now = timezone.localtime(now or timezone.now())
    lessons = (
        Lesson.objects.filter(club=club, section_id__isnull=False)
        .prefetch_related("expected_members")
        .order_by("start_time", "id")
    )
    return [lesson for lesson in lessons if lesson_is_open_for_checkin(lesson, now)]


def checkin_lesson_choices(club, members, now=None):
    """Open classes for this account, with who may attend and who already can't.

    A class with a weekly roster is left out for members who are not on it.
    Absence and attendance today are marked so the page can show them up front.
    """
    now = timezone.localtime(now or timezone.now())
    today = now.date()
    lessons = open_checkin_lessons(club, now)
    member_ids = [member.id for member in members]
    if not member_ids or not lessons:
        return []
    lesson_ids = [lesson.id for lesson in lessons]
    whole_day = set()
    specific = set()
    for member_id, lesson_id in LessonAbsence.objects.filter(
        date=today,
        member_id__in=member_ids,
    ).values_list("member_id", "lesson_id"):
        if lesson_id is None:
            whole_day.add(member_id)
        else:
            specific.add((member_id, lesson_id))
    attended = set(
        Participation.objects.filter(
            member_id__in=member_ids,
            lesson_id__in=lesson_ids,
            last_participation_date=today,
        ).values_list("member_id", "lesson_id")
    )
    choices = []
    for lesson in lessons:
        allowed = [member.id for member in members if lesson_accepts_member(lesson, member)]
        if not allowed:
            continue
        absent_ids = [
            member_id
            for member_id in allowed
            if member_id in whole_day or (member_id, lesson.id) in specific
        ]
        attended_ids = [
            member_id
            for member_id in allowed
            if (member_id, lesson.id) in attended and member_id not in set(absent_ids)
        ]
        choices.append({
            "id": lesson.id,
            "title": lesson.title,
            "start_time": lesson.start_time.strftime("%H:%M"),
            "end_time": lesson.end_time.strftime("%H:%M"),
            "allowed_member_ids": allowed,
            "absent_member_ids": absent_ids,
            "attended_member_ids": attended_ids,
        })
    return choices


def lesson_accepts_member(lesson, member) -> bool:
    roster = list(lesson.expected_members.all())
    if roster and all(row.id != member.id for row in roster):
        return False
    return True


def member_is_absent(member, lesson, day):
    return LessonAbsence.objects.filter(member=member, date=day).filter(
        models_lesson_or_day(lesson)
    ).exists()


def attendance_day_block(lesson, day):
    """Why attendance cannot be taken on this Japan date, or None.

    A weekly lesson opens only on its weekday. A one-day lesson opens only
    on occurs_on. A canceled date stays closed.
    """
    from .service_instructor_sessions import is_lesson_canceled

    occurs_on = getattr(lesson, "occurs_on", None)
    if occurs_on is not None:
        meets = occurs_on == day
    else:
        meets = lesson.weekday == day.weekday()
    if not meets:
        return "出席は、このレッスンがある日だけとれます。"
    if is_lesson_canceled(lesson, day):
        return "この日は休講のため、出席をとれません。"
    return None


def models_lesson_or_day(lesson):
    from django.db.models import Q

    return Q(lesson__isnull=True) | Q(lesson=lesson)


def models_absence_q(lesson):
    from django.db.models import Q

    return Q(lesson=lesson) | Q(lesson__isnull=True, member__expected_lessons=lesson)


def check_in_member(lesson, member):
    today = timezone.localdate()
    if member_is_absent(member, lesson, today):
        raise ValueError("この日は欠席の連絡が入っています。")
    if not lesson_accepts_member(lesson, member):
        raise ValueError("このレッスンの対象者だけが出席できます。")
    participation, _created = Participation.objects.get_or_create(
        member=member,
        lesson=lesson,
        defaults={"total_count": 0, "monthly_count": 0},
    )
    if participation.last_participation_date == today:
        return participation, False
    participation.total_count += 1
    participation.monthly_count += 1
    participation.last_participation_date = today
    participation.save()
    from .level_progress import record_level_progress

    record_level_progress(member, lesson)
    return participation, True


def generate_qr_token(club):
    club.attendance_qr_token = secrets.token_urlsafe(24)
    club.save(update_fields=["attendance_qr_token"])
    return club.attendance_qr_token


def _clock_time(value):
    text = str(value or "").strip()
    if len(text) >= 8 and text[5:6] == ":":
        return datetime.strptime(text[:8], "%H:%M:%S").time()
    return datetime.strptime(text[:5], "%H:%M").time()


def _copy_lesson_catalog(source, makeup):
    from .models import LessonPriceOffer, ReservationAddon, ReservationPrice

    addon_map = {}
    for addon in source.reservation_addons.all():
        clone = ReservationAddon.objects.create(
            club=addon.club,
            lesson=makeup,
            name=addon.name,
            amount=addon.amount,
            position=addon.position,
        )
        addon_map[addon.id] = clone
    for price in source.reservation_prices.all():
        clone = ReservationPrice.objects.create(
            club=price.club,
            lesson=makeup,
            name=price.name,
            amount=price.amount,
            position=price.position,
            audience=price.audience,
        )
        clone.addons.set(
            [addon_map.get(addon.id, addon) for addon in price.addons.all()]
        )
    for offer in source.price_offers.all():
        clone = LessonPriceOffer.objects.create(
            lesson=makeup,
            price_id=offer.price_id,
            addons_overridden=offer.addons_overridden,
        )
        if offer.addons_overridden:
            clone.addons.set(offer.addons.all())


def times_overlap(start_a, end_a, start_b, end_b) -> bool:
    return start_a < end_b and start_b < end_a


def meetings_on_day(club, day):
    """Lessons that still meet on this date, earliest first."""
    rows = []
    lessons = Lesson.objects.filter(club=club, section_id__isnull=False).order_by(
        "start_time", "id"
    )
    for lesson in lessons:
        if lesson.occurs_on:
            if lesson.occurs_on != day:
                continue
        elif lesson.weekday != day.weekday():
            continue
        if is_lesson_canceled(lesson, day):
            continue
        rows.append({
            "id": lesson.id,
            "title": lesson.title or "レッスン",
            "start_time": lesson.start_time.strftime("%H:%M"),
            "end_time": lesson.end_time.strftime("%H:%M"),
        })
    return rows


def _slot_taken(club, day, start, end, ignore_lesson_id=None):
    lessons = Lesson.objects.filter(
        club=club, section_id__isnull=False
    ).exclude(id=ignore_lesson_id)
    for lesson in lessons:
        if lesson.occurs_on:
            if lesson.occurs_on != day:
                continue
        elif lesson.weekday != day.weekday():
            continue
        if is_lesson_canceled(lesson, day):
            continue
        if times_overlap(start, end, lesson.start_time, lesson.end_time):
            return True
    return False


@transaction.atomic
def create_makeup_lesson(source, day, start, end, replaces_on=None):
    if day < timezone.localdate():
        raise ValueError("振替は今日以降の日にしてください。")
    if end <= start:
        raise ValueError("終了時刻は開始より後にしてください。")
    if replaces_on is not None and Lesson.objects.filter(
        makeup_source=source,
        replaces_on=replaces_on,
    ).exists():
        raise ValueError("この休講はすでに振替済みです。")
    if _slot_taken(source.club, day, start, end):
        raise ValueError("その時間には別のレッスンがあります。")
    makeup = Lesson.objects.create(
        club=source.club,
        instructor=source.instructor,
        section_id=source.section_id,
        title=source.title,
        weekday=day.weekday(),
        start_time=start,
        end_time=end,
        description=source.description,
        background_color=source.background_color,
        reservation_only=source.reservation_only,
        reservation_limit=source.reservation_limit,
        trial_disabled=source.trial_disabled,
        reservation_payment_options=source.reservation_payment_options,
        visitor_reservation_disabled=source.visitor_reservation_disabled,
        member_reservation_disabled=source.member_reservation_disabled,
        member_reservation_max_count=source.member_reservation_max_count,
        member_reservation_max_days_ahead=source.member_reservation_max_days_ahead,
        visitor_reservation_max_count=source.visitor_reservation_max_count,
        visitor_reservation_max_days_ahead=source.visitor_reservation_max_days_ahead,
        age_min=source.age_min,
        age_max=source.age_max,
        allowed_gender=source.allowed_gender,
        instructor_fee=source.instructor_fee,
        occurs_on=day,
        makeup_source=source,
        replaces_on=replaces_on,
    )
    makeup.reservation_menu_customized = source.reservation_menu_customized
    makeup.save(update_fields=["reservation_menu_customized"])
    makeup.allowed_plans.set(source.allowed_plans.all())
    makeup.expected_members.set(source.expected_members.all())
    _copy_lesson_catalog(source, makeup)
    for system in source.level_systems.all():
        system.lessons.add(makeup)
    from .service_instructor_sessions import default_instructors, set_default_instructors

    instructor_ids = [row.id for row in default_instructors(source)]
    if instructor_ids:
        set_default_instructors(makeup, instructor_ids)
    return makeup


def move_makeup_lesson(source, canceled_day, makeup_day, start, end):
    """Move an existing one-off makeup onto another day and time."""
    makeup = (
        Lesson.objects.filter(makeup_source=source, replaces_on=canceled_day)
        .order_by("id")
        .first()
    )
    if makeup is None:
        raise ValueError("この休講の振替はありません。")
    if not is_lesson_canceled(source, canceled_day):
        raise ValueError("この日は休講ではありません。")
    if makeup_day == canceled_day:
        raise ValueError("振替は別の日にしてください。")
    if makeup_day < timezone.localdate():
        raise ValueError("振替は今日以降の日にしてください。")
    if end <= start:
        raise ValueError("終了時刻は開始より後にしてください。")
    if _slot_taken(source.club, makeup_day, start, end, ignore_lesson_id=makeup.id):
        raise ValueError("その時間には別のレッスンがあります。")
    makeup.occurs_on = makeup_day
    makeup.weekday = makeup_day.weekday()
    makeup.start_time = start
    makeup.end_time = end
    makeup.save(update_fields=["occurs_on", "weekday", "start_time", "end_time"])
    return makeup


def reschedule_canceled_lesson(source, canceled_day, makeup_day, start, end):
    """Turn one canceled date of a lesson into a one-off class on another day."""
    if not is_lesson_canceled(source, canceled_day):
        raise ValueError("この日は休講ではありません。")
    if makeup_day == canceled_day:
        raise ValueError("振替は別の日にしてください。")
    if makeup_day < timezone.localdate():
        raise ValueError("振替は今日以降の日にしてください。")
    return create_makeup_lesson(
        source,
        makeup_day,
        start,
        end,
        replaces_on=canceled_day,
    )


def cancel_club_day(club, day, note=""):
    from .models import LessonDateStaff

    lessons = Lesson.objects.filter(club=club, section_id__isnull=False)
    count = 0
    for lesson in lessons:
        if lesson.occurs_on and lesson.occurs_on != day:
            continue
        if not lesson.occurs_on and lesson.weekday != day.weekday():
            continue
        LessonDateCancel.objects.update_or_create(
            lesson=lesson,
            date=day,
            defaults={"note": (note or "")[:200]},
        )
        LessonDateStaff.objects.filter(lesson=lesson, date=day).delete()
        drop_absences_for_canceled_lesson(lesson, day)
        count += 1
    return count


def uncancel_club_day(club, day):
    return LessonDateCancel.objects.filter(lesson__club=club, date=day).delete()[0]


def _lesson_meets_day(lesson, day):
    if lesson.section_id is None:
        return False
    if lesson.occurs_on:
        return lesson.occurs_on == day
    return lesson.weekday == day.weekday()


def _store_absence(member, lesson, day, reason):
    row = LessonAbsence.objects.filter(member=member, lesson=lesson, date=day).first()
    if row is None:
        return LessonAbsence.objects.create(
            member=member,
            lesson=lesson,
            date=day,
            reason=reason,
        )
    if row.reason != reason:
        row.reason = reason
        row.save(update_fields=["reason"])
    return row


def drop_absences_for_canceled_lesson(lesson, day):
    """A canceled class is not an absence. Drop absences that covered only that class.

    A whole-day absence is split into the member's other classes that still meet
    that day, then the whole-day row is removed.
    """
    from .service_instructor_sessions import is_lesson_canceled

    LessonAbsence.objects.filter(lesson=lesson, date=day).delete()
    expected_ids = list(lesson.expected_members.values_list("id", flat=True))
    if not expected_ids:
        return
    whole_rows = list(
        LessonAbsence.objects.filter(
            lesson__isnull=True,
            date=day,
            member_id__in=expected_ids,
        )
    )
    if not whole_rows:
        return
    reasons = {}
    for row in whole_rows:
        reasons.setdefault(row.member_id, row.reason)
    LessonAbsence.objects.filter(id__in=[row.id for row in whole_rows]).delete()
    members = Member.objects.filter(id__in=reasons).prefetch_related("expected_lessons")
    for member in members:
        reason = reasons.get(member.id, "")
        for other in member.expected_lessons.all():
            if other.id == lesson.id or other.section_id is None:
                continue
            if not _meets(other, day) or is_lesson_canceled(other, day):
                continue
            if LessonAbsence.objects.filter(member=member, lesson=other, date=day).exists():
                continue
            LessonAbsence.objects.create(
                member=member,
                lesson=other,
                date=day,
                reason=reason,
            )


def save_absences(*, member, dates, lesson, reason):
    from .service_instructor_sessions import is_lesson_canceled

    reason = (reason or "").strip()
    if len(reason) > 500:
        raise ValueError("理由は500文字以内で入力してください。")
    today = timezone.localdate()
    expected = list(
        member.expected_lessons.filter(section_id__isnull=False)
    ) if lesson is None else []
    created = []
    for day in dates:
        if day < today:
            raise ValueError("過去の日は欠席にできません。")
        if lesson is None:
            meeting = [row for row in expected if _lesson_meets_day(row, day)]
            if not meeting:
                raise ValueError("その日に来る予定のレッスンはありません。")
            open_lessons = [
                row for row in meeting
                if not is_lesson_canceled(row, day) and not member_is_absent(member, row, day)
            ]
            if not open_lessons:
                raise ValueError("その日は欠席か休講なので、追加できません。")
            for row in open_lessons:
                created.append(_store_absence(member, row, day, reason))
            continue
        if lesson.occurs_on and lesson.occurs_on != day:
            raise ValueError("そのレッスンはその日にはありません。")
        if not lesson.occurs_on and lesson.weekday != day.weekday():
            raise ValueError("そのレッスンはその曜日にはありません。")
        if not lesson.expected_members.filter(id=member.id).exists():
            raise ValueError("このレッスンの対象者だけが欠席を出せます。")
        if is_lesson_canceled(lesson, day):
            raise ValueError("この日は休講です。")
        if member_is_absent(member, lesson, day):
            raise ValueError("この日は欠席の連絡が入っています。")
        created.append(_store_absence(member, lesson, day, reason))
    return created


def _meets(lesson, day):
    if lesson.occurs_on:
        return lesson.occurs_on == day
    return lesson.weekday == day.weekday()


def _canceled_pairs(lessons):
    if not lessons:
        return set()
    return set(
        LessonDateCancel.objects.filter(lesson__in=lessons).values_list("lesson_id", "date")
    )


def _expected_on(lessons, day, canceled=None):
    titles = []
    for lesson in lessons:
        if not _meets(lesson, day):
            continue
        if canceled is not None and (lesson.id, day) in canceled:
            continue
        titles.append(lesson.title or "レッスン")
    return titles


def absence_history(member):
    rows = list(
        LessonAbsence.objects.filter(member=member)
        .select_related("lesson")
        .order_by("-date", "id")
    )
    expected = list(
        member.expected_lessons.filter(section_id__isnull=False).order_by(
            "weekday", "start_time", "id"
        )
    )
    canceled = _canceled_pairs(expected)
    months = []
    by_month = {}
    for row in rows:
        key = row.date.strftime("%Y-%m")
        bucket = by_month.get(key)
        if bucket is None:
            bucket = {
                "month": key,
                "label": f"{row.date.year}年{row.date.month}月",
                "lesson_absences": 0,
                "whole_days": 0,
                "rows": [],
            }
            by_month[key] = bucket
            months.append(bucket)
        whole_day = row.lesson_id is None
        if whole_day:
            bucket["whole_days"] += 1
        else:
            bucket["lesson_absences"] += 1
        bucket["rows"].append({
            "id": row.id,
            "date": row.date.isoformat(),
            "whole_day": whole_day,
            "lesson_title": "" if whole_day else (row.lesson.title or "レッスン"),
            "lessons": _expected_on(expected, row.date, canceled) if whole_day else [],
            "reason": row.reason,
        })
    attended = Participation.objects.filter(member=member).count()
    lesson_absences = sum(month["lesson_absences"] for month in months)
    whole_days = sum(month["whole_days"] for month in months)
    # A whole day counts once per class that was still on. A class that was
    # off that day is not an absence.
    absence_slots = 0
    for row in rows:
        if row.lesson_id is None:
            scheduled = [lesson for lesson in expected if _meets(lesson, row.date)]
            if not scheduled:
                absence_slots += 1
                continue
            absence_slots += sum(
                1 for lesson in scheduled if (lesson.id, row.date) not in canceled
            )
        elif (row.lesson_id, row.date) not in canceled:
            absence_slots += 1
    tracked = attended + absence_slots
    return {
        "scheduled": bool(expected),
        "lesson_absences": lesson_absences,
        "whole_days": whole_days,
        "attended": attended,
        "absence_slots": absence_slots,
        "tracked": tracked,
        "absence_percent": (
            round(100.0 * absence_slots / tracked, 1) if tracked else 0.0
        ),
        "months": months,
    }


def _lesson_minutes(lesson) -> int:
    start = lesson.start_time
    end = lesson.end_time
    if not start or not end:
        return 0
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    if minutes < 0:
        minutes += 24 * 60
    return minutes


def absence_span(member, start, end):
    """How many scheduled classes fell between two dates, and how many were absences.

    A class that was off that day is left out of the counts and the time.
    Time is that class's start-to-end length, once per day it was scheduled.
    Attended time is the scheduled time that was not marked absent, minus
    minutes recorded as late. A late arrival on an absent day is ignored.
    """
    from datetime import timedelta

    if end < start:
        raise ValueError("終了日は開始日以降にしてください。")
    if (end - start).days > 800:
        raise ValueError("期間は800日以内にしてください。")
    lessons = list(
        member.expected_lessons.filter(section_id__isnull=False).order_by(
            "weekday", "start_time", "id"
        )
    )
    canceled = set(
        LessonDateCancel.objects.filter(
            lesson__in=lessons,
            date__gte=start,
            date__lte=end,
        ).values_list("lesson_id", "date")
    ) if lessons else set()
    absences = LessonAbsence.objects.filter(
        member=member,
        date__gte=start,
        date__lte=end,
    )
    whole_days = {row.date for row in absences if row.lesson_id is None}
    lesson_days = {(row.lesson_id, row.date) for row in absences if row.lesson_id}
    tardies = {
        (row.lesson_id, row.date): row.minutes
        for row in LessonTardy.objects.filter(
            member=member,
            date__gte=start,
            date__lte=end,
        )
    }
    per_lesson = []
    total_held = 0
    total_absent = 0
    absent_minutes = 0
    attended_minutes = 0
    tardy_minutes = 0
    for lesson in lessons:
        held = 0
        absent = 0
        length = _lesson_minutes(lesson)
        day = start
        while day <= end:
            if _meets(lesson, day) and (lesson.id, day) not in canceled:
                held += 1
                if day in whole_days or (lesson.id, day) in lesson_days:
                    absent += 1
                    absent_minutes += length
                else:
                    late = min(tardies.get((lesson.id, day), 0), length)
                    tardy_minutes += late
                    attended_minutes += length - late
            day += timedelta(days=1)
        per_lesson.append({
            "lesson_id": lesson.id,
            "title": lesson.title or "レッスン",
            "held": held,
            "absent": absent,
        })
        total_held += held
        total_absent += absent
    return {
        "lessons": per_lesson,
        "held": total_held,
        "absent": total_absent,
        "absent_minutes": absent_minutes,
        "attended_minutes": attended_minutes,
        "tardy_minutes": tardy_minutes,
    }


def save_tardy(member, lesson, day, minutes):
    """Record how late a member was. The date cannot be after today."""
    from django.db.models import Q

    if lesson.club_id != member.club_id:
        raise ValueError("レッスンが見つかりません。")
    if not member.expected_lessons.filter(id=lesson.id).exists():
        raise ValueError("このレッスンの予定に入っていません。")
    if day > timezone.localdate():
        raise ValueError("遅刻は、レッスンの当日か、それより後に記録できます。")
    if not _meets(lesson, day):
        raise ValueError("その日はこのレッスンがありません。")
    if is_lesson_canceled(lesson, day):
        raise ValueError("この日は休講です。")
    absent = LessonAbsence.objects.filter(member=member, date=day).filter(
        Q(lesson=lesson) | Q(lesson__isnull=True)
    ).exists()
    if absent:
        raise ValueError("この日は欠席なので、遅刻にはできません。")
    length = _lesson_minutes(lesson)
    if length < 2:
        raise ValueError("このレッスンは遅刻を記録できる長さがありません。")
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        raise ValueError("遅刻の時間を選んでください。")
    if minutes < 1 or minutes >= length:
        raise ValueError("遅刻は1分から、レッスンの長さより1分短い時間までです。")
    row, _created = LessonTardy.objects.update_or_create(
        member=member,
        lesson=lesson,
        date=day,
        defaults={"minutes": minutes},
    )
    return row
