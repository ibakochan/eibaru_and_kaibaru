"""Pay-at-the-venue (cash) reservations for lessons and events.

A cash reservation is confirmed the moment it is made, so it holds a spot,
gets a confirmation email, and can be cancelled from the emailed link like
any other reservation. Its status is "paid" (confirmed). The money side is
tracked separately:

* paid_at is empty until the owner marks the cash as received.
* no_show is set by the owner when the person never came.
* Only reservations that are marked paid, and neither cancelled nor a
  no-show, count toward the 1% platform fee. The fee is added to the next
  platform invoice together with the cash member invoices.
"""

from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from .models import EventReservation, Reservation


STRIPE = "stripe"
CASH = "cash"

OPTION_STRIPE = "stripe"
OPTION_CASH = "cash"
OPTION_BOTH = "both"
PAYMENT_OPTIONS = (OPTION_STRIPE, OPTION_CASH, OPTION_BOTH)
DEFAULT_PAYMENT_OPTION = OPTION_STRIPE

# Past cash reservations stay on the owner's list this long, so cash that
# came in after the lesson (or a no-show) can still be recorded.
CASH_ACTION_WINDOW_DAYS = 60

ACTION_PAID = "paid"
ACTION_UNPAID = "unpaid"
ACTION_NO_SHOW = "no_show"
ACTION_CLEAR_NO_SHOW = "clear_no_show"
ACTION_CANCEL = "cancel"
ACTIONS = (
    ACTION_PAID,
    ACTION_UNPAID,
    ACTION_NO_SHOW,
    ACTION_CLEAR_NO_SHOW,
    ACTION_CANCEL,
)
PAST_DATE_MESSAGE = "予約日を過ぎた予約の状態は変えられません。"

KIND_LESSON = "lesson"
KIND_EVENT = "event"


class CashReservationError(Exception):
    def __init__(self, message, status_code=400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


# ---------------------------------------------------------------------
# Which payment methods a lesson or event offers
# ---------------------------------------------------------------------


def clean_payment_option(value, *, default=DEFAULT_PAYMENT_OPTION):
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text not in PAYMENT_OPTIONS:
        raise ValueError("支払い方法の設定が正しくありません。")
    return text


def card_payments_ready(club):
    """Card needs a connected account that has finished Stripe's form."""
    return bool(getattr(club, "stripe_account_id", None)) and bool(
        getattr(club, "stripe_onboarding_completed", False)
    )


def allowed_payment_methods(club, option):
    """Methods a visitor may pick. Until onboarding finishes, the venue is the only way."""
    if not card_payments_ready(club):
        return {CASH}
    if option not in PAYMENT_OPTIONS:
        option = DEFAULT_PAYMENT_OPTION
    if option == OPTION_BOTH:
        return {STRIPE, CASH}
    return {option}


def resolve_payment_method(*, club, option, requested, amount, subject):
    """Pick "stripe" or "cash" for a priced reservation.

    Free reservations never need a payment method, so None comes back and
    the caller keeps its existing free-reservation behaviour. A request that
    names no method gets card payment when the lesson or event offers it,
    which is what older clients expect.
    """
    if not amount or amount <= 0:
        return None

    allowed = allowed_payment_methods(club, option)
    method = str(requested or "").strip().lower()

    if not method:
        return STRIPE if STRIPE in allowed else CASH

    if method not in (STRIPE, CASH):
        raise ValueError("無効な支払い方法です。")

    if method in allowed:
        return method

    if method == CASH:
        raise ValueError(
            f"この{subject}では、現地でのお支払いを利用できません。"
        )

    if not getattr(club, "stripe_account_id", None):
        raise ValueError(
            "このクラブではオンライン決済が設定されていません。"
        )

    raise ValueError(
        f"この{subject}では、カード払いを利用できません。"
    )


def is_cash_reservation(reservation):
    return (
        (getattr(reservation, "payment_method", "") or "") == CASH
        and (reservation.amount or 0) > 0
    )


def cash_state(reservation):
    """None for non-cash rows, else "unpaid", "paid" or "no_show"."""
    if not is_cash_reservation(reservation):
        return None
    if reservation.no_show:
        return "no_show"
    if reservation.paid_at is not None:
        return "paid"
    return "unpaid"


# ---------------------------------------------------------------------
# Owner actions: mark paid, undo, no-show
# ---------------------------------------------------------------------


def has_started(reservation, *, now=None):
    """True once the lesson or event time has come."""
    now = now or timezone.now()

    if isinstance(reservation, EventReservation):
        return reservation.event.starts_at <= now

    start = datetime.combine(
        reservation.reservation_date,
        reservation.lesson.start_time,
    )
    start = timezone.make_aware(start, timezone.get_current_timezone())
    return start <= now


def cash_reservation_date(reservation):
    """Calendar date that decides when a cash booking locks, in Japan."""
    if isinstance(reservation, EventReservation):
        starts = reservation.event.starts_at
        if timezone.is_naive(starts):
            starts = timezone.make_aware(starts, timezone.get_current_timezone())
        return timezone.localtime(starts).date()
    return reservation.reservation_date


def cash_date_is_past(reservation, today=None):
    today = today or timezone.localdate()
    return cash_reservation_date(reservation) < today


def cash_month_is_closed(reservation, today=None):
    """True once the visit's calendar month is over.

    The owner can still mark cash received after the visit day, through
    the end of that month. The next month is too late.
    """
    today = today or timezone.localdate()
    visit = cash_reservation_date(reservation)
    return (visit.year, visit.month) < (today.year, today.month)


CLOSED_MONTH_MESSAGE = "前の月の予約は受領済みにできません。"


def _authenticated(user):
    return user is not None and getattr(user, "is_authenticated", False)


def _is_owner(reservation, user):
    return _authenticated(user) and reservation.club.owner_id == user.id


def _manages_cash(reservation, user):
    """Owner for lessons. Owner or an events manager for events."""
    if not _authenticated(user):
        return False
    if reservation.club.owner_id == user.id:
        return True
    if isinstance(reservation, EventReservation):
        from .manager_permissions import has_permission

        return has_permission(user, reservation.club, "events")
    return False


def _instructor_member(user, club):
    from django.db.models import Q

    from .models import Member

    if not _authenticated(user):
        return None
    return (
        Member.objects.filter(club=club, is_instructor=True)
        .filter(Q(user=user) | Q(owner=user))
        .order_by("id")
        .first()
    )


def _teaches_lesson(user, reservation):
    """True when this instructor is scheduled for that lesson on that date."""
    if isinstance(reservation, EventReservation):
        return False
    member = _instructor_member(user, reservation.club)
    if member is None or reservation.lesson_id is None:
        return False
    from .models import LessonDateStaff

    staff = (
        LessonDateStaff.objects.filter(
            lesson_id=reservation.lesson_id,
            date=reservation.reservation_date,
        )
        .prefetch_related("members")
        .first()
    )
    if staff is not None:
        return staff.members.filter(instructor_id=member.id).exists()
    lesson = reservation.lesson
    if lesson.lesson_instructors.filter(instructor_id=member.id).exists():
        return True
    return lesson.instructor_id == member.id


def _live_cash_row(reservation):
    return (
        is_cash_reservation(reservation)
        and reservation.status == "paid"
        and not reservation.canceled
        and not reservation.is_deleted
        and not getattr(reservation, "refunded_at", None)
    )


def owner_cash_flags(reservation, user, *, now=None):
    """Cash buttons for the owner, an events manager, or the lesson's instructor.

    A previous date locks received, no-show, and restore. Cancel stays open.
    The instructor can cancel or mark a no-show on a lesson they teach.
    Only the owner marks cash received.
    """
    flags = {
        "can_mark_paid": False,
        "can_unmark_paid": False,
        "can_mark_no_show": False,
        "can_clear_no_show": False,
        "can_cancel": False,
    }

    if not _live_cash_row(reservation):
        return flags

    owner = _manages_cash(reservation, user)
    instructor = (
        not owner
        and not isinstance(reservation, EventReservation)
        and _teaches_lesson(user, reservation)
    )
    if not owner and not instructor:
        return flags

    if cash_date_is_past(reservation):
        if not reservation.no_show:
            flags["can_cancel"] = True
        if (
            owner
            and not reservation.no_show
            and reservation.paid_at is None
            and not cash_month_is_closed(reservation)
        ):
            flags["can_mark_paid"] = True
        return flags

    if reservation.no_show:
        if owner:
            flags["can_clear_no_show"] = True
        return flags

    if reservation.paid_at is not None:
        if owner:
            flags["can_unmark_paid"] = not reservation.platform_fee_applied
        flags["can_cancel"] = True
        return flags

    flags["can_cancel"] = True
    flags["can_mark_no_show"] = has_started(reservation, now=now)
    if owner:
        flags["can_mark_paid"] = True
    return flags


def cancel_blocked_message(reservation):
    """Why a participant cannot cancel a cash reservation, or None."""
    if not is_cash_reservation(reservation):
        return None
    if reservation.no_show:
        return (
            "欠席として記録された予約はキャンセルできません。"
            "ご不明な点はクラブにお問い合わせください。"
        )
    if reservation.paid_at is not None:
        return (
            "お支払い済みの予約はキャンセルできません。"
            "ご不明な点はクラブにお問い合わせください。"
        )
    return None


def _load_locked(kind, reservation_id):
    if kind == KIND_EVENT:
        return (
            EventReservation.objects
            .select_for_update()
            .select_related("club", "event")
            .filter(id=reservation_id, is_deleted=False)
            .first()
        )
    return (
        Reservation.objects
        .select_for_update()
        .select_related("club", "lesson")
        .filter(id=reservation_id, is_deleted=False)
        .first()
    )


def apply_cash_action(*, kind, reservation_id, action, user):
    """Run one owner action on a cash reservation and return its new state."""
    if action not in ACTIONS:
        raise CashReservationError("この操作は利用できません。", 404)

    if user is None or not getattr(user, "is_authenticated", False):
        raise CashReservationError("ログインが必要です。", 401)

    with transaction.atomic():
        reservation = _load_locked(kind, reservation_id)

        if reservation is None:
            raise CashReservationError("予約が見つかりません。", 404)

        if action == ACTION_PAID and cash_month_is_closed(reservation):
            raise CashReservationError(CLOSED_MONTH_MESSAGE)
        if (
            cash_date_is_past(reservation)
            and action not in (ACTION_CANCEL, ACTION_PAID)
        ):
            raise CashReservationError(PAST_DATE_MESSAGE)

        owner = _manages_cash(reservation, user)
        instructor = (
            not owner
            and kind == KIND_LESSON
            and _teaches_lesson(user, reservation)
        )
        if not owner and not instructor:
            raise CashReservationError(
                "操作できるのはクラブのオーナーだけです。",
                403,
            )
        if instructor and action not in (ACTION_CANCEL, ACTION_NO_SHOW):
            raise CashReservationError(
                "受領の記録はクラブのオーナーが行います。",
                403,
            )

        if not is_cash_reservation(reservation):
            raise CashReservationError("現地払いの予約ではありません。")

        if reservation.canceled:
            raise CashReservationError(
                "キャンセルされた予約は変更できません。"
                "先にキャンセルを取り消してください。"
            )

        if reservation.status != "paid":
            raise CashReservationError("確定した予約ではありません。")

        _run_action(reservation, action)

    reservation = _load_locked(kind, reservation_id)
    return payload_for(reservation, user)


def _run_action(reservation, action):
    if action == ACTION_PAID:
        if reservation.no_show:
            raise CashReservationError(
                "欠席として記録されています。"
                "先に欠席を取り消してください。"
            )
        if reservation.paid_at is None:
            reservation.paid_at = timezone.now()
            reservation.save(update_fields=["paid_at"])
        return

    if action == ACTION_UNPAID:
        if reservation.paid_at is None:
            return
        if reservation.platform_fee_applied:
            raise CashReservationError(
                "この支払いはすでにKaibaruの手数料に含まれているため、"
                "取り消せません。"
            )
        reservation.paid_at = None
        reservation.save(update_fields=["paid_at"])
        return

    if action == ACTION_NO_SHOW:
        if reservation.paid_at is not None:
            raise CashReservationError(
                "お支払い済みの予約は欠席にできません。"
                "先に支払いを取り消してください。"
            )
        if not has_started(reservation):
            raise CashReservationError(
                "開始前の予約は欠席にできません。"
            )
        if not reservation.no_show:
            reservation.no_show = True
            reservation.save(update_fields=["no_show"])
        return

    if action == ACTION_CANCEL:
        if reservation.no_show:
            raise CashReservationError(
                "欠席として記録された予約はキャンセルできません。"
                "先に欠席を取り消してください。"
            )
        if not reservation.canceled:
            reservation.canceled = True
            reservation.save(update_fields=["canceled"])
        return

    if reservation.no_show:
        reservation.no_show = False
        reservation.save(update_fields=["no_show"])


def payload_for(reservation, user):
    return {
        "reservation_id": reservation.id,
        "payment_method": reservation.payment_method,
        "cash_status": cash_state(reservation),
        "paid_at": (
            reservation.paid_at.isoformat() if reservation.paid_at else None
        ),
        "no_show": reservation.no_show,
        "canceled": reservation.canceled,
        **owner_cash_flags(reservation, user),
    }


def action_window_start(today=None):
    today = today or timezone.localdate()
    return today - timedelta(days=CASH_ACTION_WINDOW_DAYS)


def mark_past_cash_lesson_and_event_reservations_paid(now=None):
    """Mark open cash lessons and events received once their date has passed.

    The event date is the event's start date. Stripe bookings are left
    alone. Canceled and no-show rows stay as they are.
    """
    now = now or timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now, timezone.get_current_timezone())
    today = timezone.localtime(now).date()
    start_of_today = timezone.make_aware(
        datetime.combine(today, time.min),
        timezone.get_current_timezone(),
    )
    open_cash = dict(
        payment_method=CASH,
        status="paid",
        canceled=False,
        no_show=False,
        is_deleted=False,
        paid_at__isnull=True,
        refunded_at__isnull=True,
        amount__gt=0,
    )
    lesson_count = Reservation.objects.filter(
        reservation_date__lt=today,
        **open_cash,
    ).update(paid_at=now)
    event_count = EventReservation.objects.filter(
        event__starts_at__lt=start_of_today,
        **open_cash,
    ).update(paid_at=now)
    return lesson_count + event_count
