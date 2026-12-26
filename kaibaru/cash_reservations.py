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
from django.db.models import Q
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
ACTION_RESTORE_PAID = "restore_paid"
ACTIONS = (
    ACTION_PAID,
    ACTION_UNPAID,
    ACTION_NO_SHOW,
    ACTION_CLEAR_NO_SHOW,
    ACTION_CANCEL,
    ACTION_RESTORE_PAID,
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


def cash_month_is_early(reservation, today=None):
    """True while the visit's calendar month has not started.

    Cash cannot be marked received before the lesson or event month.
    """
    today = today or timezone.localdate()
    visit = cash_reservation_date(reservation)
    return (today.year, today.month) < (visit.year, visit.month)


def cash_paid_month_open(reservation, today=None):
    """True only during the lesson or event's own calendar month."""
    return not cash_month_is_closed(reservation, today) and not cash_month_is_early(
        reservation, today
    )


def lesson_staff_reservation_q(today=None):
    """Today and later, plus unpaid cash from earlier days of this month.

    Staff can still mark those cash bookings received or canceled until
    the month ends, so they stay on the lesson list until then.
    """
    today = today or timezone.localdate()
    month_start = today.replace(day=1)
    return Q(reservation_date__gte=today) | Q(
        reservation_date__gte=month_start,
        reservation_date__lt=today,
        payment_method=CASH,
        amount__gt=0,
        canceled=False,
        no_show=False,
        paid_at__isnull=True,
        refunded_at__isnull=True,
    )


CLOSED_MONTH_MESSAGE = "前の月の予約は受領済みにできません。"
EARLY_MONTH_MESSAGE = "予約の月より前は受領済みにできません。"


def _authenticated(user):
    return user is not None and getattr(user, "is_authenticated", False)


def _is_owner(reservation, user):
    return _authenticated(user) and reservation.club.owner_id == user.id


def _club_member_for_user(user, club, *, instructors_only=False, managers_only=False):
    from django.db.models import Q

    from .models import Member

    if not _authenticated(user):
        return None
    qs = Member.objects.filter(club=club).filter(Q(user=user) | Q(owner=user))
    if instructors_only:
        qs = qs.filter(is_instructor=True)
    if managers_only:
        qs = qs.filter(is_manager=True)
    return qs.order_by("id").first()


def _is_manager(user, club):
    return _club_member_for_user(user, club, managers_only=True) is not None


def _is_instructor(user, club):
    return _club_member_for_user(user, club, instructors_only=True) is not None


HOUSEHOLD_PAID_MESSAGE = (
    "自分のアカウントの会員は受領済みにできません。"
    "ほかの指導者、管理人、またはオーナーに記録してもらってください。"
)


def _household_member_ids_if_staff(club, user):
    """Member ids on this account, when the account has an instructor or manager.

    None when it does not. The club owner is not blocked. Cached on the user
    for the rest of this request so a reservation list does not query per row.
    """
    if not _authenticated(user) or club.owner_id == user.id:
        return None
    cache = getattr(user, "_household_paid_block_cache", None)
    if cache is None:
        cache = {}
        user._household_paid_block_cache = cache
    if club.id in cache:
        return cache[club.id]
    from django.db.models import Q

    from .models import Member

    rows = list(
        Member.objects.filter(club=club)
        .filter(Q(user=user) | Q(owner=user))
        .values_list("id", "is_instructor", "is_manager")
    )
    ids = None
    if any(is_instructor or is_manager for _member_id, is_instructor, is_manager in rows):
        ids = {member_id for member_id, _instructor, _manager in rows}
    cache[club.id] = ids
    return ids


def _blocks_own_household_paid(reservation, user):
    member_id = getattr(reservation, "member_id", None)
    if not member_id:
        return False
    household = _household_member_ids_if_staff(reservation.club, user)
    return household is not None and member_id in household


def _manages_cash(reservation, user):
    """Owner, or events manager for events, or any manager for lessons."""
    if not _authenticated(user):
        return False
    if reservation.club.owner_id == user.id:
        return True
    if isinstance(reservation, EventReservation):
        from .manager_permissions import has_permission

        return has_permission(user, reservation.club, "events") or _is_manager(
            user, reservation.club
        )
    return _is_manager(user, reservation.club)


def _lesson_floor_staff(reservation, user):
    """Owner, any club instructor, or any manager may handle lesson cash on the floor."""
    if not _authenticated(user):
        return False
    if reservation.club.owner_id == user.id:
        return True
    if isinstance(reservation, EventReservation):
        return _manages_cash(reservation, user)
    return _is_instructor(user, reservation.club) or _is_manager(
        user, reservation.club
    )


def _history_editor(reservation, user):
    """Owner or manager: paid/canceled list and corrections there."""
    if not _authenticated(user):
        return False
    if reservation.club.owner_id == user.id:
        return True
    return _is_manager(user, reservation.club)


def _live_cash_row(reservation):
    return (
        is_cash_reservation(reservation)
        and reservation.status == "paid"
        and not reservation.canceled
        and not reservation.is_deleted
        and not getattr(reservation, "refunded_at", None)
    )


CLOSED_MONTH_EDIT_MESSAGE = "前の月の予約は変更できません。"


def owner_cash_flags(reservation, user, *, now=None):
    """Cash buttons for floor staff and history editors.

    Floor staff (owner, any instructor, any manager) can mark received,
    no-show, or cancel unpaid cash. History editors (owner, manager) can
    switch current-month cash between received and canceled, or clear
    no-show. Paid is never unmarked back to unpaid (that would return
    the booking to the lesson floor).
    """
    flags = {
        "can_mark_paid": False,
        "can_unmark_paid": False,
        "can_mark_no_show": False,
        "can_clear_no_show": False,
        "can_cancel": False,
        "can_restore_paid": False,
        "household_paid_blocked": False,
        "paid_month_early": False,
    }

    history = _history_editor(reservation, user)
    floor = _lesson_floor_staff(reservation, user)
    own_household = _blocks_own_household_paid(reservation, user)

    # Canceled cash: history can restore to received in the current month.
    if (
        is_cash_reservation(reservation)
        and reservation.status == "paid"
        and reservation.canceled
        and not reservation.is_deleted
        and not getattr(reservation, "refunded_at", None)
    ):
        if history and cash_paid_month_open(reservation):
            if own_household:
                flags["household_paid_blocked"] = True
            else:
                flags["can_restore_paid"] = True
        return flags

    if not _live_cash_row(reservation):
        return flags

    if not floor and not history:
        return flags

    # Previous calendar months are locked for every cash status change.
    if cash_month_is_closed(reservation):
        return flags

    if reservation.no_show:
        if history:
            flags["can_clear_no_show"] = True
        return flags

    if reservation.paid_at is not None:
        # History editors: paid ↔ canceled only. Do not unmark to unpaid
        # (that would put the booking back on the lesson floor).
        if history and not reservation.platform_fee_applied:
            flags["can_cancel"] = True
        return flags

    if not floor:
        return flags

    flags["can_cancel"] = True
    if cash_date_is_past(reservation):
        if cash_paid_month_open(reservation):
            if own_household:
                flags["household_paid_blocked"] = True
            else:
                flags["can_mark_paid"] = True
        return flags

    flags["can_mark_no_show"] = has_started(reservation, now=now)
    if cash_paid_month_open(reservation):
        if own_household:
            flags["household_paid_blocked"] = True
        else:
            flags["can_mark_paid"] = True
    elif cash_month_is_early(reservation) and not own_household:
        flags["paid_month_early"] = True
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


def _load_reservation(kind, reservation_id, *, for_update=False):
    if kind == KIND_EVENT:
        qs = EventReservation.objects.select_related("club", "event").filter(
            id=reservation_id, is_deleted=False
        )
    else:
        qs = Reservation.objects.select_related("club", "lesson").filter(
            id=reservation_id, is_deleted=False
        )
    if for_update:
        qs = qs.select_for_update()
    return qs.first()


def apply_cash_action(*, kind, reservation_id, action, user):
    """Run a cash reservation action and return its new state."""
    if action not in ACTIONS:
        raise CashReservationError("この操作は利用できません。", 404)

    if user is None or not getattr(user, "is_authenticated", False):
        raise CashReservationError("ログインが必要です。", 401)

    with transaction.atomic():
        reservation = _load_reservation(kind, reservation_id, for_update=True)

        if reservation is None:
            raise CashReservationError("予約が見つかりません。", 404)

        if action == ACTION_PAID and cash_month_is_closed(reservation):
            raise CashReservationError(CLOSED_MONTH_MESSAGE)
        if action == ACTION_PAID and cash_month_is_early(reservation):
            raise CashReservationError(EARLY_MONTH_MESSAGE)
        # History corrections (undo paid / clear no-show / restore) must
        # work after the visit day. Cancel of an already-paid row is gated
        # below.
        if (
            cash_date_is_past(reservation)
            and action
            not in (
                ACTION_CANCEL,
                ACTION_PAID,
                ACTION_UNPAID,
                ACTION_CLEAR_NO_SHOW,
                ACTION_RESTORE_PAID,
            )
        ):
            raise CashReservationError(PAST_DATE_MESSAGE)

        if not is_cash_reservation(reservation):
            raise CashReservationError("現地払いの予約ではありません。")

        if reservation.status != "paid":
            raise CashReservationError("確定した予約ではありません。")

        floor = _lesson_floor_staff(reservation, user)
        history = _history_editor(reservation, user)

        if action == ACTION_RESTORE_PAID:
            if not history:
                raise CashReservationError(
                    "この操作はオーナーか管理人が行います。",
                    403,
                )
            if cash_month_is_closed(reservation):
                raise CashReservationError(CLOSED_MONTH_EDIT_MESSAGE)
            if cash_month_is_early(reservation):
                raise CashReservationError(EARLY_MONTH_MESSAGE)
            if not reservation.canceled:
                raise CashReservationError(
                    "キャンセルされていない予約です。"
                )
            if getattr(reservation, "refunded_at", None):
                raise CashReservationError(
                    "返金済みの予約は戻せません。"
                )
            _assert_cash_restore_has_spot(kind, reservation)
        elif reservation.canceled:
            raise CashReservationError(
                "キャンセルされた予約は変更できません。"
                "先にキャンセルを取り消してください。"
            )
        elif action in (ACTION_UNPAID, ACTION_CLEAR_NO_SHOW):
            if not history:
                raise CashReservationError(
                    "この操作はオーナーか管理人が行います。",
                    403,
                )
            if cash_month_is_closed(reservation):
                raise CashReservationError(CLOSED_MONTH_EDIT_MESSAGE)
        elif action == ACTION_CANCEL and reservation.paid_at is not None:
            if not history:
                raise CashReservationError(
                    "受領済みの予約は、受領・キャンセル一覧からオーナーか管理人が変更します。",
                    403,
                )
            if cash_month_is_closed(reservation):
                raise CashReservationError(CLOSED_MONTH_EDIT_MESSAGE)
            if reservation.platform_fee_applied:
                raise CashReservationError(
                    "この支払いはすでにKaibaruの手数料に含まれているため、"
                    "取り消せません。"
                )
        elif action in (ACTION_PAID, ACTION_NO_SHOW, ACTION_CANCEL):
            if not floor:
                raise CashReservationError(
                    "操作できるのはオーナー、管理人、指導者です。",
                    403,
                )
        else:
            raise CashReservationError("この操作は利用できません。", 404)

        if action in (ACTION_PAID, ACTION_RESTORE_PAID) and _blocks_own_household_paid(
            reservation, user
        ):
            raise CashReservationError(HOUSEHOLD_PAID_MESSAGE, 403)

        _run_action(reservation, action)

    reservation = _load_reservation(kind, reservation_id, for_update=False)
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
        update_fields = []
        if reservation.paid_at is not None:
            # Canceling a received cash booking also clears paid_at so
            # it no longer counts as income for that month.
            reservation.paid_at = None
            update_fields.append("paid_at")
        if not reservation.canceled:
            reservation.canceled = True
            update_fields.append("canceled")
        if update_fields:
            reservation.save(update_fields=update_fields)
        return

    if action == ACTION_RESTORE_PAID:
        # Accidental cancel fix: bring the booking back as received.
        reservation.canceled = False
        reservation.no_show = False
        if reservation.paid_at is None:
            reservation.paid_at = timezone.now()
        reservation.save(update_fields=["canceled", "no_show", "paid_at"])
        return

    if reservation.no_show:
        reservation.no_show = False
        reservation.save(update_fields=["no_show"])


def _assert_cash_restore_has_spot(kind, reservation):
    """Block restore when the lesson/event is already full again."""
    try:
        if kind == KIND_EVENT or isinstance(reservation, EventReservation):
            from .service_event import assert_event_has_spots, hold_cutoff_at

            assert_event_has_spots(
                event=reservation.event,
                hold_cutoff=hold_cutoff_at(),
                needed=1,
                exclude_ids=[reservation.id],
            )
        else:
            from .rules_reservations import assert_lesson_has_spots, hold_cutoff_at

            assert_lesson_has_spots(
                lesson=reservation.lesson,
                reservation_date=reservation.reservation_date,
                hold_cutoff=hold_cutoff_at(),
                needed=1,
                exclude_ids=[reservation.id],
            )
    except ValueError as exc:
        raise CashReservationError(
            str(exc) or "定員に達しているため、キャンセルを取り消せません。"
        ) from exc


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
