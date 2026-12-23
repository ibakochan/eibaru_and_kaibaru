import json
import secrets

from django.db import IntegrityError, transaction

from .cash_reservations import resolve_payment_method
from .models import Club, Lesson, Reservation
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
    display_reservation_name,
    hold_cutoff_at,
    hold_is_active,
    make_reservation_key,
    normalize_reservation_name,
    request_is_fresh,
)
from .service_reservation_start import queue_reservation_start_email


MAX_TRIAL_PARTICIPANTS = 10


class TrialReservationService:

    @staticmethod
    def participants_from_post(post):
        raw = post.get("participants", "").strip()

        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "予約者情報の形式が正しくありません。"
                ) from exc

            if not isinstance(payload, list):
                raise ValueError(
                    "予約者情報の形式が正しくありません。"
                )

            return payload

        return [
            {
                "full_name": post.get("full_name", ""),
                "age": post.get("age", ""),
                "gender": post.get("gender", ""),
            }
        ]

    @staticmethod
    def create_reservations(
        *,
        club,
        lesson,
        reservation_date,
        email,
        phone_number="",
        user=None,
        participants,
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

        prepared = _prepare_trial_request(
            club=club,
            lesson=lesson,
            reservation_date=reservation_date,
            email=email,
            phone_number=phone_number,
            user=user,
            participants=participants,
            payment_method=payment_method,
            price_id=price_id,
            addon_ids=addon_ids,
        )
        instant = is_instant_confirm(club)
        resume_checkout = False
        replace_checkout = False
        open_rows = []

        try:
            with transaction.atomic():
                token, reservation_ids = _save_trial_reservations(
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
                open_rows = _open_checkout_rows(reservation_ids)
                resume_checkout = bool(open_rows)
                if resume_checkout and not all(
                    same_checkout_person(
                        row,
                        user=prepared["user"],
                        email=prepared["email"],
                        full_name=row.full_name,
                    )
                    for row in open_rows
                ):
                    raise ValueError(
                        "この体験予約はお支払い手続き中です。"
                        "メールのリンクからお支払いを続けてください。"
                    )
                replace_checkout = resume_checkout and any(
                    checkout_content_changed(
                        row,
                        amount=prepared["reservation_price"],
                        price_name=prepared["price_name"],
                        payment_method=prepared["payment_method"],
                    )
                    for row in open_rows
                )
                if not instant and not resume_checkout:
                    queue_reservation_start_email(token)
        except IntegrityError:
            existing = (
                Reservation.objects
                .filter(reservation_key__in=prepared["keys"])
                .exclude(start_token="")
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
                "この体験予約はすでに申し込み済みです。"
                "メールをご確認ください。"
            )

        if replace_checkout:
            if _revise_trial_checkout(
                open_rows,
                prepared["club"],
                amount=prepared["reservation_price"],
                price_name=prepared["price_name"],
                payment_method=prepared["payment_method"],
            ):
                raise ValueError(
                    "この体験予約はすでに申し込み済みです。"
                )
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


def _open_checkout_rows(reservation_ids):
    cutoff = hold_cutoff_at()
    return [
        row
        for row in Reservation.objects.filter(id__in=reservation_ids)
        if row.status == Reservation.Status.UNPAID and hold_is_active(row, cutoff)
    ]


def _revise_trial_checkout(rows, club, *, amount, price_name, payment_method):
    session_id = next(
        (row.stripe_checkout_session_id for row in rows if row.stripe_checkout_session_id),
        None,
    )
    if session_id and club.stripe_account_id:
        view = read_stripe_payment(
            rows[0],
            club.stripe_account_id,
            metadata_key="reservation_id",
        )
        if view.paid:
            record_stripe_payment(rows[0], view)
            return True
        expire_checkout_session(club.stripe_account_id, session_id)
    for row in rows:
        row.amount = amount
        row.price_name = price_name
        row.payment_method = payment_method
        row.stripe_checkout_session_id = None
        row.stripe_payment_intent_id = None
        row.save(
            update_fields=[
                "amount",
                "price_name",
                "payment_method",
                "stripe_checkout_session_id",
                "stripe_payment_intent_id",
            ]
        )
    return False


def _email_sent_result(reservation_ids):
    return {
        "success": True,
        "email_sent": True,
        "requires_checkout": False,
        "paid": False,
        "reservation_id": reservation_ids[0],
        "reservation_ids": reservation_ids,
    }


def _prepare_trial_request(
    *,
    club,
    lesson,
    reservation_date,
    email,
    phone_number,
    user,
    participants,
    payment_method="",
    price_id=None,
    addon_ids=None,
):
    if lesson.club_id != club.id:
        raise ValueError(
            "このレッスンは指定されたクラブに属していません。"
        )

    if user is not None:
        from .models import Member

        if Member.objects.filter(club=club, user=user).exists():
            raise ValueError(
                "会員の方は体験予約をご利用できません。"
            )

    from .layout_templates import club_has_member_section

    if not club_has_member_section(club.page_content) or club.trials_disabled:
        raise ValueError(
            "現在、体験予約を受け付けていません。"
        )

    if lesson.trial_disabled:
        raise ValueError(
            "このレッスンでは体験予約を受け付けていません。"
        )

    from .service_reservation_catalog import resolve_reservation_quote

    quote = resolve_reservation_quote(lesson, "trial", price_id, addon_ids)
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

    assert_reservation_horizon(
        reservation_date=reservation_date,
        max_days_ahead=None,
    )

    # Free trials keep the card label they always had. Priced ones are
    # card or pay-at-the-venue, whichever this lesson offers.
    payment_method = resolve_payment_method(
        club=club,
        option=lesson.reservation_payment_options,
        requested=payment_method,
        amount=reservation_price,
        subject="レッスン",
    ) or Reservation.PaymentMethod.STRIPE

    if user is not None:
        email = (user.email or "").strip().lower()

        if not email:
            raise ValueError(
                "アカウントにメールアドレスが"
                "登録されていません。"
            )
    else:
        email = (email or "").strip().lower()

        if not email:
            raise ValueError(
                "メールアドレスを入力してください。"
            )

    people = _clean_participants(
        participants,
        lesson=lesson,
    )

    phone_number = (phone_number or "").strip()

    keys = [
        make_reservation_key(
            kind="trial",
            lesson_id=lesson.id,
            reservation_date=reservation_date,
            email=email,
            normalized_name=person["normalized_name"],
        )
        for person in people
    ]

    return {
        "club": club,
        "lesson": lesson,
        "reservation_date": reservation_date,
        "email": email,
        "phone_number": phone_number,
        "user": user,
        "people": people,
        "reservation_price": reservation_price,
        "price_name": price_name,
        "keys": keys,
        "payment_method": payment_method,
    }


def _clean_participants(participants, *, lesson):
    if not isinstance(participants, list) or not participants:
        raise ValueError("予約者を入力してください。")

    if len(participants) > MAX_TRIAL_PARTICIPANTS:
        raise ValueError(
            f"体験予約は一度に{MAX_TRIAL_PARTICIPANTS}人までです。"
        )

    cleaned = []
    seen = set()

    for index, raw in enumerate(participants, start=1):
        if not isinstance(raw, dict):
            raise ValueError(
                "予約者情報の形式が正しくありません。"
            )

        full_name = display_reservation_name(
            raw.get("full_name", "")
        )
        label = full_name or f"{index}人目"

        if not full_name:
            raise ValueError(
                f"{label}のお名前を入力してください。"
            )

        normalized_name = normalize_reservation_name(full_name)

        if normalized_name in seen:
            raise ValueError(
                "同じお名前が複数入力されています。"
            )

        seen.add(normalized_name)

        age = _clean_age(raw.get("age", None), label)
        gender = _clean_gender(raw.get("gender", ""), label)

        if age is None:
            raise ValueError(f"{label}の年齢を入力してください。")
        if not gender:
            raise ValueError(f"{label}の性別を入力してください。")

        try:
            assert_visitor_eligible_for_lesson(
                age=age,
                gender=gender,
                lesson=lesson,
            )
        except ValueError as exc:
            if len(participants) > 1:
                raise ValueError(f"{label}さん: {exc}") from exc
            raise

        cleaned.append(
            {
                "full_name": full_name,
                "normalized_name": normalized_name,
                "age": age,
                "gender": gender,
            }
        )

    return cleaned


def _clean_age(raw_age, label):
    if raw_age is None or raw_age == "":
        return None

    if isinstance(raw_age, bool):
        raise ValueError(
            f"{label}の年齢の形式が正しくありません。"
        )

    if isinstance(raw_age, float):
        if not raw_age.is_integer():
            raise ValueError(
                f"{label}の年齢の形式が正しくありません。"
            )
        raw_age = int(raw_age)

    try:
        age = int(raw_age)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{label}の年齢の形式が正しくありません。"
        ) from exc

    if age < 0 or age > 120:
        raise ValueError(
            f"{label}の年齢の形式が正しくありません。"
        )

    return age


def _clean_gender(raw_gender, label):
    gender = str(raw_gender or "").strip()

    if gender and gender not in ("male", "female"):
        raise ValueError(
            f"{label}の性別の指定が正しくありません。"
        )

    return gender


def _save_trial_reservations(
    *,
    club,
    lesson,
    reservation_date,
    email,
    phone_number,
    user,
    people,
    reservation_price,
    keys,
    price_name="",
    payment_method=Reservation.PaymentMethod.STRIPE,
):
    from django.utils import timezone

    now = timezone.now()
    hold_cutoff = hold_cutoff_at(now)

    Club.objects.select_for_update().get(pk=club.pk)
    locked_lesson = (
        Lesson.objects
        .select_for_update()
        .get(id=lesson.id)
    )

    existing_rows = list(
        Reservation.objects
        .select_for_update()
        .filter(
            club=club,
            reservation_type=Reservation.ReservationType.TRIAL,
            email__iexact=email,
        )
    )

    grouped = []

    for person in people:
        rows = [
            row
            for row in existing_rows
            if normalize_reservation_name(row.full_name)
            == person["normalized_name"]
        ]
        row, kind = _classify_trial_rows(
            rows,
            now=now,
            hold_cutoff=hold_cutoff,
        )
        grouped.append((person, rows, row, kind))

    resend_rows = _matching_pending_group(
        grouped,
        lesson=locked_lesson,
        reservation_date=reservation_date,
    )

    if resend_rows is not None:
        for person in people:
            row = next(
                item
                for item in resend_rows
                if normalize_reservation_name(item.full_name)
                == person["normalized_name"]
            )
            row.full_name = person["full_name"]
            row.phone_number = phone_number
            row.age = person["age"]
            row.gender = person["gender"]
            row.amount = reservation_price
            row.payment_method = payment_method
            row.user = user
            row.requested_at = now
            row.save(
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

        return (
            resend_rows[0].start_token,
            [row.id for row in resend_rows],
        )

    unpaid_group = []
    for person, rows, row, kind in grouped:
        if kind == "unpaid" and row is not None and row.start_token:
            unpaid_group.append(row)
            continue
        if kind in ("paid", "unpaid"):
            raise ValueError(
                _trial_blocker_message(
                    person["full_name"],
                    kind,
                )
            )
    if unpaid_group:
        if len(unpaid_group) == len(grouped):
            tokens = {row.start_token for row in unpaid_group}
            if len(tokens) == 1:
                return (
                    unpaid_group[0].start_token,
                    [row.id for row in unpaid_group],
                )
        raise ValueError(
            _trial_blocker_message(
                unpaid_group[0].full_name,
                "unpaid",
            )
        )

    deleted_ids = set()
    tokens_to_clear = set()

    for person, rows, row, kind in grouped:
        if kind == "pending" and row.start_token:
            tokens_to_clear.add(row.start_token)

        for existing in _replaceable_trial_rows(
            rows,
            hold_cutoff=hold_cutoff,
        ):
            if existing.id in deleted_ids or existing.is_deleted:
                continue

            deleted_ids.add(existing.id)
            existing.delete()

    if tokens_to_clear:
        leftover = (
            Reservation.objects
            .select_for_update()
            .filter(
                start_token__in=tokens_to_clear,
                status=Reservation.Status.NOT_STARTED,
            )
        )

        for existing in leftover:
            if existing.id in deleted_ids or existing.is_deleted:
                continue

            deleted_ids.add(existing.id)
            existing.delete()

    assert_lesson_has_spots(
        lesson=locked_lesson,
        reservation_date=reservation_date,
        hold_cutoff=hold_cutoff,
        needed=len(people),
    )

    token = secrets.token_urlsafe(32)
    created_ids = []

    for person, key in zip(people, keys):
        from .reservation_cancel import (
            lock_reservation_for_booking,
            settle_canceled_card,
        )

        existing = settle_canceled_card(
            lock_reservation_for_booking(Reservation, key)
        )
        if existing is not None and getattr(existing, "_reopened", False):
            created_ids.append(existing.id)
            continue
        if existing is not None:
            if (
                existing.status == Reservation.Status.PAID
                and not existing.canceled
            ):
                if existing.is_deleted:
                    existing.is_deleted = False
                    existing.save(update_fields=["is_deleted"])
                raise ValueError(
                    f"{person['full_name']}さんは、このクラブで"
                    "体験予約をすでにご利用済みです。"
                )

            # A canceled trial stays on file and does not block a new one.
            if not existing.canceled:
                payment_view = read_stripe_payment(
                    existing,
                    club.stripe_account_id,
                    metadata_key="reservation_id",
                )
            else:
                payment_view = None
            if payment_view is not None and payment_view.paid:
                record_stripe_payment(existing, payment_view)
                send_visitor_reservation_confirmation_email.delay(
                    existing.id
                )
                raise ValueError(
                    f"{person['full_name']}さんは、このクラブで"
                    "体験予約をすでにご利用済みです。"
                )
            if payment_view is not None and payment_view.open_url and existing.start_token:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted"])
                return existing.start_token, [existing.id]
            if payment_view is not None and payment_view.open_url:
                raise ValueError(
                    f"{person['full_name']}さんの体験予約は"
                    "お支払い手続き中です。"
                    "メールのリンクからお支払いを続けてください。"
                )
            if payment_view is not None and not payment_view.confirmed_unpaid:
                raise ValueError(
                    "決済の確認ができませんでした。"
                    "しばらくしてからもう一度お試しください。"
                )

            existing.is_deleted = False
            existing.lesson = locked_lesson
            existing.club = club
            existing.user = user
            existing.payment_method = payment_method
            existing.reservation_type = Reservation.ReservationType.TRIAL
            existing.status = Reservation.Status.NOT_STARTED
            existing.full_name = person["full_name"]
            existing.email = email
            existing.phone_number = phone_number
            existing.age = person["age"]
            existing.gender = person["gender"]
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
            created_ids.append(existing.id)
            continue

        reservation = Reservation.objects.create(
            lesson=locked_lesson,
            club=club,
            member=None,
            user=user,
            payment_method=payment_method,
            reservation_type=Reservation.ReservationType.TRIAL,
            status=Reservation.Status.NOT_STARTED,
            full_name=person["full_name"],
            email=email,
            phone_number=phone_number,
            age=person["age"],
            gender=person["gender"],
            amount=reservation_price,
            price_name=price_name,
            currency="jpy",
            reservation_date=reservation_date,
            reservation_key=key,
            start_token=token,
            requested_at=now,
        )
        created_ids.append(reservation.id)

    return token, created_ids


def _classify_trial_rows(rows, *, now, hold_cutoff):
    for row in rows:
        if row.status == Reservation.Status.PAID and not row.canceled:
            if row.is_deleted:
                row.is_deleted = False
                row.save(update_fields=["is_deleted"])
            return row, "paid"

    for row in rows:
        if row.is_deleted:
            continue

        if (
            row.status == Reservation.Status.UNPAID
            and hold_is_active(row, hold_cutoff)
        ):
            return row, "unpaid"

    for row in rows:
        if row.is_deleted:
            continue

        if (
            row.status == Reservation.Status.NOT_STARTED
            and request_is_fresh(row, now)
            and row.start_token
        ):
            return row, "pending"

    return None, None


def _matching_pending_group(grouped, *, lesson, reservation_date):
    if any(item[3] != "pending" for item in grouped):
        return None

    rows = [row for _, _, row, _ in grouped]
    tokens = {row.start_token for row in rows}

    if len(tokens) != 1:
        return None

    token_count = (
        Reservation.objects
        .filter(
            start_token=rows[0].start_token,
            status=Reservation.Status.NOT_STARTED,
        )
        .count()
    )

    if token_count != len(rows):
        return None

    if any(
        row.lesson_id != lesson.id
        or row.reservation_date != reservation_date
        for row in rows
    ):
        return None

    return rows


def _replaceable_trial_rows(rows, *, hold_cutoff):
    replaceable = []

    for row in rows:
        if row.status == Reservation.Status.PAID:
            continue

        if (
            row.status == Reservation.Status.UNPAID
            and hold_is_active(row, hold_cutoff)
        ):
            continue

        replaceable.append(row)

    return replaceable


def _trial_blocker_message(name, kind):
    if kind == "paid":
        return (
            f"{name}さんは、このクラブで体験予約を"
            "すでにご利用済みです。"
        )

    return (
        f"{name}さんの体験予約はお支払い手続き中です。"
        "メールのリンクからお支払いを続けてください。"
    )
