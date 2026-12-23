import secrets

from django.db import IntegrityError, transaction
from django.utils import timezone

from .cash_reservations import resolve_payment_method
from .models import Reservation
from .reservation_checkout_recovery import (
    checkout_content_changed,
    expire_checkout_session,
    read_stripe_payment,
    record_stripe_payment,
    same_checkout_person,
)
from .tasks_emails import send_visitor_reservation_confirmation_email
from .rules_eligibility import assert_visitor_eligible_for_lesson
from .rules_reservations import (
    assert_lesson_has_spots,
    assert_reservation_horizon,
    assert_visitor_reservation_caps,
    display_reservation_name,
    hold_cutoff_at,
    hold_is_active,
    make_reservation_key,
    request_is_fresh,
    resolve_max_days_ahead,
)
from .service_reservation_start import queue_reservation_start_email


class VisitorReservationService:

    @staticmethod
    def create_reservation(
        *,
        club,
        lesson,
        reservation_date,
        full_name,
        email,
        phone_number="",
        user=None,
        age=None,
        gender="",
        payment_method="",
        price_id=None,
        addon_ids=None,
    ):
        from .visitor_booking import (
            assert_visitor_booking_auth,
            create_result_from_begin,
            is_instant_confirm,
        )
        from .service_reservation_start import (
            ReservationStartError,
            ReservationStartService,
        )

        assert_visitor_booking_auth(club, user)

        prepared = _prepare_visitor_request(
            club=club,
            lesson=lesson,
            reservation_date=reservation_date,
            full_name=full_name,
            email=email,
            phone_number=phone_number,
            user=user,
            age=age,
            gender=gender,
            payment_method=payment_method,
            price_id=price_id,
            addon_ids=addon_ids,
        )
        instant = is_instant_confirm(club)
        resume_checkout = False
        replace_checkout = False

        try:
            with transaction.atomic():
                token, reservation_ids = _save_visitor_reservation(
                    **prepared
                )
                from .reservation_cancel import reopened_paid_card

                saved = list(
                    Reservation.objects.filter(id__in=reservation_ids)
                )
                if reopened_paid_card(saved):
                    return {
                        "reservation_id": reservation_ids[0],
                        "reservation_ids": reservation_ids,
                        "success": True,
                        "paid": True,
                        "requires_checkout": False,
                    }
                open_row = _open_checkout_row(reservation_ids)
                resume_checkout = open_row is not None
                if resume_checkout and not same_checkout_person(
                    open_row,
                    user=prepared["user"],
                    email=prepared["email"],
                    full_name=prepared["full_name"],
                ):
                    raise ValueError(
                        "このレッスンの予約はお支払い手続き中です。"
                        "メールのリンクからお支払いを続けてください。"
                    )
                replace_checkout = resume_checkout and checkout_content_changed(
                    open_row,
                    amount=prepared["reservation_price"],
                    price_name=prepared["price_name"],
                    payment_method=prepared["payment_method"],
                )
                if not instant and not resume_checkout:
                    queue_reservation_start_email(token)
        except IntegrityError:
            existing = (
                Reservation.objects
                .filter(reservation_key=prepared["reservation_key"])
                .first()
            )

            if existing and existing.start_token:
                if instant:
                    try:
                        begin_result = ReservationStartService.begin(
                            existing.start_token,
                            charge_user=user,
                        )
                    except ReservationStartError as exc:
                        raise ValueError(exc.message) from exc
                    return create_result_from_begin(
                        begin_result=begin_result,
                        reservation_id=existing.id,
                        reservation_ids=[existing.id],
                    )

                from .tasks_emails import (
                    send_reservation_start_email,
                )

                send_reservation_start_email.delay(
                    existing.start_token
                )

                return _email_sent_result([existing.id])

            raise ValueError(
                "このレッスンの予約処理がすでに開始されています。"
            )

        if replace_checkout:
            if _revise_lesson_checkout(
                open_row,
                prepared["club"],
                amount=prepared["reservation_price"],
                price_name=prepared["price_name"],
                payment_method=prepared["payment_method"],
                full_name=prepared["full_name"],
                phone_number=prepared["phone_number"],
            ):
                raise ValueError("このレッスンはすでに予約済みです。")
            try:
                begin_result = ReservationStartService.begin(
                    token,
                    force_new=True,
                    charge_user=user,
                )
            except ReservationStartError as exc:
                raise ValueError(exc.message) from exc
            return create_result_from_begin(
                begin_result=begin_result,
                reservation_id=reservation_ids[0],
                reservation_ids=reservation_ids,
            )

        if instant or resume_checkout:
            try:
                begin_result = ReservationStartService.begin(
                    token,
                    charge_user=user,
                )
            except ReservationStartError as exc:
                raise ValueError(exc.message) from exc
            return create_result_from_begin(
                begin_result=begin_result,
                reservation_id=reservation_ids[0],
                reservation_ids=reservation_ids,
            )

        return _email_sent_result(reservation_ids)


def _open_checkout_row(reservation_ids):
    cutoff = hold_cutoff_at()
    for row in Reservation.objects.filter(id__in=reservation_ids):
        if row.status == Reservation.Status.UNPAID and hold_is_active(row, cutoff):
            return row
    return None


def _revise_lesson_checkout(
    reservation,
    club,
    *,
    amount,
    price_name,
    payment_method,
    full_name,
    phone_number,
):
    session_id = reservation.stripe_checkout_session_id
    if session_id and club.stripe_account_id:
        view = read_stripe_payment(
            reservation,
            club.stripe_account_id,
            metadata_key="reservation_id",
        )
        if view.paid:
            record_stripe_payment(reservation, view)
            return True
        expire_checkout_session(club.stripe_account_id, session_id)
    reservation.amount = amount
    reservation.price_name = price_name
    reservation.payment_method = payment_method
    reservation.full_name = full_name
    reservation.phone_number = phone_number
    reservation.stripe_checkout_session_id = None
    reservation.stripe_payment_intent_id = None
    reservation.save(
        update_fields=[
            "amount",
            "price_name",
            "payment_method",
            "full_name",
            "phone_number",
            "stripe_checkout_session_id",
            "stripe_payment_intent_id",
        ]
    )
    return False


def _assert_visitor_room(
    *,
    lesson,
    club,
    reservation_date,
    email,
    hold_cutoff,
    exclude_ids=None,
):
    assert_lesson_has_spots(
        lesson=lesson,
        reservation_date=reservation_date,
        hold_cutoff=hold_cutoff,
        needed=1,
        exclude_ids=exclude_ids,
    )
    assert_visitor_reservation_caps(
        club=club,
        lesson=lesson,
        email=email,
        hold_cutoff=hold_cutoff,
        exclude_ids=exclude_ids,
        additional=1,
    )


def _email_sent_result(reservation_ids):
    return {
        "success": True,
        "email_sent": True,
        "requires_checkout": False,
        "paid": False,
        "reservation_id": reservation_ids[0],
        "reservation_ids": reservation_ids,
    }


def _prepare_visitor_request(
    *,
    club,
    lesson,
    reservation_date,
    full_name,
    email,
    phone_number,
    user,
    age,
    gender,
    payment_method="",
    price_id=None,
    addon_ids=None,
):
    if lesson.club_id != club.id:
        raise ValueError(
            "このレッスンは指定されたクラブに属していません。"
        )

    if club.visitor_reservations_disabled:
        raise ValueError(
            "現在、ビジター予約を受け付けていません。"
        )

    if lesson.visitor_reservation_disabled:
        raise ValueError(
            "このレッスンではビジター予約を受け付けていません。"
        )

    from .service_reservation_catalog import resolve_reservation_quote

    quote = resolve_reservation_quote(lesson, "visitor", price_id, addon_ids)
    reservation_price = quote["amount"]
    price_name = quote["price_name"]

    from .charge_amounts import normalize_paid_amount

    reservation_price = normalize_paid_amount(reservation_price)

    if lesson.weekday != reservation_date.weekday():
        raise ValueError(
            "選択した日付がレッスンの曜日と一致していません。"
        )

    from .service_instructor_sessions import assert_lesson_date_open

    assert_lesson_date_open(lesson, reservation_date)

    from .reservation_person import parse_required_age_gender

    age, gender = parse_required_age_gender(age, gender)

    assert_visitor_eligible_for_lesson(
        age=age,
        gender=gender,
        lesson=lesson,
    )

    assert_reservation_horizon(
        reservation_date=reservation_date,
        max_days_ahead=resolve_max_days_ahead(
            lesson.visitor_reservation_max_days_ahead,
            club.visitor_reservation_max_days_ahead,
        ),
    )

    # Free reservations keep the card label they always had. Priced ones
    # are card or pay-at-the-venue, whichever this lesson offers.
    payment_method = resolve_payment_method(
        club=club,
        option=lesson.reservation_payment_options,
        requested=payment_method,
        amount=reservation_price,
        subject="レッスン",
    ) or Reservation.PaymentMethod.STRIPE

    full_name = display_reservation_name(full_name)
    phone_number = (phone_number or "").strip()
    gender = gender or ""

    if not full_name:
        raise ValueError("お名前を入力してください。")

    if user is not None:
        email = (user.email or "").strip().lower()

        if not email:
            raise ValueError(
                "アカウントにメールアドレスが登録されていません。"
            )
    else:
        email = (email or "").strip().lower()

        if not email:
            raise ValueError("メールアドレスを入力してください。")

    reservation_key = make_reservation_key(
        kind="visitor",
        lesson_id=lesson.id,
        reservation_date=reservation_date,
        email=email,
    )

    return {
        "club": club,
        "lesson": lesson,
        "reservation_date": reservation_date,
        "full_name": full_name,
        "email": email,
        "phone_number": phone_number,
        "user": user,
        "age": age,
        "gender": gender,
        "reservation_price": reservation_price,
        "price_name": price_name,
        "reservation_key": reservation_key,
        "payment_method": payment_method,
    }


def _save_visitor_reservation(
    *,
    club,
    lesson,
    reservation_date,
    full_name,
    email,
    phone_number,
    user,
    age,
    gender,
    reservation_price,
    reservation_key,
    price_name="",
    payment_method=Reservation.PaymentMethod.STRIPE,
):
    now = timezone.now()
    hold_cutoff = hold_cutoff_at(now)

    from .reservation_cancel import (
        lock_reservation_for_booking,
        settle_canceled_card,
    )

    existing = settle_canceled_card(
        lock_reservation_for_booking(Reservation, reservation_key)
    )
    if existing is not None and getattr(existing, "_reopened", False):
        return existing.start_token, [existing.id]

    if existing:
        if existing.status == Reservation.Status.PAID and not existing.canceled:
            if existing.is_deleted:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted"])

            raise ValueError("このレッスンはすでに予約済みです。")

        revived = False
        if not existing.canceled:
            revived = existing.is_deleted
        if revived:
            payment_view = read_stripe_payment(
                existing,
                club.stripe_account_id,
                metadata_key="reservation_id",
            )
            if payment_view.paid:
                record_stripe_payment(existing, payment_view)
                send_visitor_reservation_confirmation_email.delay(
                    existing.id
                )
                raise ValueError("このレッスンはすでに予約済みです。")
            _assert_visitor_room(
                lesson=lesson,
                club=club,
                reservation_date=reservation_date,
                email=email,
                hold_cutoff=hold_cutoff,
            )
            if payment_view.open_url and existing.start_token:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted"])
                return existing.start_token, [existing.id]
            if payment_view.open_url:
                raise ValueError(
                    "このレッスンの予約はお支払い手続き中です。"
                    "メールのリンクからお支払いを続けてください。"
                )
            if not payment_view.confirmed_unpaid:
                raise ValueError(
                    "決済の確認ができませんでした。"
                    "しばらくしてからもう一度お試しください。"
                )
            existing.is_deleted = False
        elif (
            not existing.canceled
            and existing.status == Reservation.Status.UNPAID
            and hold_is_active(existing, hold_cutoff)
        ):
            if existing.start_token:
                return existing.start_token, [existing.id]
            raise ValueError(
                "このレッスンの予約はお支払い手続き中です。"
                "メールのリンクからお支払いを続けてください。"
            )

        if (
            not revived
            and not existing.canceled
            and existing.status == Reservation.Status.NOT_STARTED
            and request_is_fresh(existing, now)
            and existing.start_token
        ):
            existing.full_name = full_name
            existing.phone_number = phone_number
            existing.age = age
            existing.gender = gender
            existing.amount = reservation_price
            existing.price_name = price_name
            existing.payment_method = payment_method
            existing.user = user
            existing.requested_at = now
            existing.save(
                update_fields=[
                    "full_name",
                    "phone_number",
                    "age",
                    "gender",
                    "amount",
                    "payment_method",
                    "user",
                    "requested_at",
                ]
            )

            return existing.start_token, [existing.id]

        _assert_visitor_room(
            lesson=lesson,
            club=club,
            reservation_date=reservation_date,
            email=email,
            hold_cutoff=hold_cutoff,
        )

        token = secrets.token_urlsafe(32)
        existing.lesson = lesson
        existing.club = club
        existing.user = user
        existing.payment_method = payment_method
        existing.reservation_type = Reservation.ReservationType.VISITOR
        existing.status = Reservation.Status.NOT_STARTED
        existing.full_name = full_name
        existing.email = email
        existing.phone_number = phone_number
        existing.age = age
        existing.gender = gender
        existing.amount = reservation_price
        existing.price_name = price_name
        existing.currency = "jpy"
        existing.reservation_date = reservation_date
        existing.start_token = token
        existing.requested_at = now
        existing.checkout_started_at = None
        existing.stripe_checkout_session_id = None
        existing.stripe_payment_intent_id = None
        existing.paid_at = None
        existing.canceled = False
        existing.no_show = False
        existing.confirmation_email_sent = False
        existing.trial_staff_email_sent = False
        existing.platform_fee_applied = False
        existing.refunded_at = None
        existing.refund_started_at = None
        existing.stripe_refund_id = None
        existing.net_yen = None
        existing.save()

        return token, [existing.id]

    _assert_visitor_room(
        lesson=lesson,
        club=club,
        reservation_date=reservation_date,
        email=email,
        hold_cutoff=hold_cutoff,
    )

    token = secrets.token_urlsafe(32)

    reservation = Reservation.objects.create(
        lesson=lesson,
        club=club,
        member=None,
        user=user,
        payment_method=payment_method,
        reservation_type=Reservation.ReservationType.VISITOR,
        status=Reservation.Status.NOT_STARTED,
        full_name=full_name,
        email=email,
        phone_number=phone_number,
        age=age,
        gender=gender,
        amount=reservation_price,
        price_name=price_name,
        currency="jpy",
        reservation_date=reservation_date,
        reservation_key=reservation_key,
        start_token=token,
        requested_at=now,
    )

    return token, [reservation.id]
