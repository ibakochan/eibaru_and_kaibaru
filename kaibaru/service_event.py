import hashlib
import json
import logging
import re
import secrets
import unicodedata
from datetime import datetime, timedelta

import stripe
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .custom_domain_hosts import club_public_host
from .cash_reservations import (
    DEFAULT_PAYMENT_OPTION,
    OPTION_CASH,
    allowed_payment_methods,
    card_payments_ready,
    clean_payment_option,
    resolve_payment_method,
)
from .charge_amounts import (
    normalize_paid_amount,
    persisted_charge_amount,
    platform_fee_kwargs,
)

from .models import (
    Bracket,
    Club,
    Competition,
    Division,
    Duel,
    Event,
    EventAddon,
    EventPrice,
    EventReservation,
    EventReservationAddon,
    TeamBattle,
    TeamTournament,
    Test,
    Tournament,
)
from .reservation_checkout_recovery import (
    checkout_content_changed,
    expire_checkout_session,
    may_still_appear,
    read_stripe_payment,
    record_stripe_payment,
    same_checkout_person,
    soft_delete_reservation,
)
from .stripe_service import (
    charge_default_card,
    get_or_create_stripe_customer,
    saved_card_checkout_options,
)


logger = logging.getLogger(__name__)

stripe.api_key = settings.STRIPE_SECRET_KEY

STRIPE_CHECKOUT_MINUTES = 30
RESERVATION_HOLD_MINUTES = 31
START_LINK_HOURS = 72
CHECKOUT_CREATE_GRACE_SECONDS = 60

WEEKDAY_NAMES = [
    "月曜日",
    "火曜日",
    "水曜日",
    "木曜日",
    "金曜日",
    "土曜日",
    "日曜日",
]


class EventStartError(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


def selected_event_price(event, price_id, kind=None):
    try:
        price_pk = int(price_id)
    except (TypeError, ValueError):
        raise ValueError("料金を選んでください。")

    price = event.prices.filter(id=price_pk).prefetch_related("addons").first()
    if price is None:
        raise ValueError("選択した料金は見つかりません。")
    if kind == "member" and not price.for_members:
        raise ValueError("この料金は会員向けではありません。")
    if kind == "visitor" and not price.for_visitors:
        raise ValueError("この料金は一般向けではありません。")
    return price


def quote_event_selection(price, addon_ids=None):
    allowed = {addon.id: addon for addon in price.addons.all()}
    selected = []
    seen = set()
    for raw in addon_ids or []:
        try:
            addon_id = int(raw)
        except (TypeError, ValueError):
            raise ValueError("選択した追加メニューは、この料金では選べません。")
        if addon_id in seen:
            continue
        seen.add(addon_id)
        addon = allowed.get(addon_id)
        if addon is None:
            raise ValueError("選択した追加メニューは、この料金では選べません。")
        selected.append(addon)
    extra = sum(addon.amount for addon in selected)
    amount = normalize_paid_amount(price.amount + extra)
    return amount, price.name, selected


def reservation_addon_signature(reservation):
    from .service_event_read import reservation_addons

    return tuple((addon.name, addon.amount) for addon in reservation_addons(reservation))


def selected_addon_signature(selected):
    return tuple((addon.name, addon.amount) for addon in selected)


def write_reservation_addons(reservation, selected):
    reservation.addons.all().delete()
    EventReservationAddon.objects.bulk_create([
        EventReservationAddon(
            reservation=reservation,
            addon=addon,
            name=addon.name,
            amount=addon.amount,
            position=index,
        )
        for index, addon in enumerate(selected)
    ])
    cache = getattr(reservation, "_prefetched_objects_cache", None)
    if cache is not None:
        cache.pop("addons", None)


def event_addon_text(reservation, english=False):
    from .service_event_read import reservation_addons

    rows = reservation_addons(reservation)
    if not rows:
        return ""
    parts = []
    for addon in rows:
        if addon.amount == 0:
            yen = "Free" if english else "無料"
        else:
            yen = f"¥{addon.amount:,}"
        parts.append(f"{addon.name} {yen}")
    return (", " if english else "、").join(parts)


def audience_allows(event, kind):
    if event.audience == Event.Audience.BOTH:
        return True
    if kind == "member":
        return event.audience == Event.Audience.MEMBERS
    if kind == "visitor":
        return event.audience == Event.Audience.VISITORS
    return False


def hold_cutoff_at(now=None):
    now = now or timezone.now()
    return now - timedelta(minutes=RESERVATION_HOLD_MINUTES)


def unpaid_hold_q(hold_cutoff):
    started_recently = Q(checkout_started_at__gte=hold_cutoff) | Q(
        checkout_started_at__isnull=True,
        created_at__gte=hold_cutoff,
    )
    return Q(
        status=EventReservation.Status.UNPAID,
        canceled=False,
        is_deleted=False,
    ) & started_recently


def hold_is_active(reservation, hold_cutoff):
    started = reservation.checkout_started_at or reservation.created_at
    return started >= hold_cutoff


def request_is_fresh(reservation, now=None):
    now = now or timezone.now()
    if reservation.event.starts_at <= now:
        return False
    requested_at = reservation.requested_at or reservation.created_at
    return requested_at >= now - timedelta(hours=START_LINK_HOURS)


def held_reservations(event, hold_cutoff):
    return (
        EventReservation.objects
        .filter(event=event)
        .filter(
            Q(status=EventReservation.Status.PAID, canceled=False, is_deleted=False)
            | unpaid_hold_q(hold_cutoff)
        )
    )


def assert_event_has_spots(*, event, hold_cutoff, needed=1, exclude_ids=None):
    if event.reservation_limit is None:
        return

    spots = held_reservations(event, hold_cutoff)
    if exclude_ids:
        spots = spots.exclude(id__in=list(exclude_ids))

    if spots.count() + needed > event.reservation_limit:
        raise ValueError("このイベントは満員です。")


def format_event_when(event, language="ja"):
    local = timezone.localtime(event.starts_at)
    if language == "en":
        weekday = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][local.weekday()]
        return f"{local.strftime('%B')} {local.day}, {local.year} ({weekday}) {local.strftime('%H:%M')}"
    weekday = WEEKDAY_NAMES[local.weekday()]
    return local.strftime(f"%Y年%m月%d日（{weekday}） %H:%M")


def member_reservation_key(event, member):
    return hashlib.sha256(
        f"event-member:{event.id}:{member.id}".encode()
    ).hexdigest()


def visitor_reservation_key(event, email):
    return hashlib.sha256(
        f"event-visitor:{event.id}:{email}".encode()
    ).hexdigest()


def _require_terms_accepted(event, accepted):
    if not (event.terms or "").strip():
        return
    if accepted is True or str(accepted or "").strip().lower() in {"1", "true", "on", "yes"}:
        return
    raise ValueError("参加条件に同意してください。")


def _require_upcoming(event):
    if event.canceled_at:
        raise ValueError("このイベントは中止になりました。")
    if event.archive_visibility:
        raise ValueError("このイベントは終了しています。")
    if event.reservations_paused:
        raise ValueError("このイベントは一時停止中のため、予約できません。")
    if event.starts_at <= timezone.now():
        raise ValueError("このイベントの予約受付は終了しています。")


def _registration_closed_message(event, now=None):
    now = now or timezone.now()
    sheet = (
        Test.objects
        .filter(event_id=event.id)
        .only("frozen_at", "reservations_open_until")
        .first()
    )
    frozen_label = "このテストは凍結されているため、予約できません。"
    if sheet is None:
        sheet = (
            Competition.objects
            .filter(event_id=event.id)
            .only("frozen_at", "reservations_open_until")
            .first()
        )
        frozen_label = "この競技は凍結されているため、予約できません。"
    if sheet is None:
        sheet = (
            Duel.objects
            .filter(event_id=event.id)
            .only("frozen_at", "reservations_open_until")
            .first()
        )
        frozen_label = "この対戦は凍結されているため、予約できません。"
    if sheet is None:
        sheet = (
            Tournament.objects
            .filter(event_id=event.id)
            .only("frozen_at", "reservations_open_until")
            .first()
        )
        frozen_label = "このトーナメントは凍結されているため、予約できません。"
    if sheet is None:
        sheet = (
            TeamBattle.objects
            .filter(event_id=event.id)
            .only("frozen_at", "reservations_open_until")
            .first()
        )
        frozen_label = "この団体戦は凍結されているため、予約できません。"
    if sheet is None:
        sheet = (
            TeamTournament.objects
            .filter(event_id=event.id)
            .only("frozen_at", "reservations_open_until")
            .first()
        )
        frozen_label = "この団体トーナメントは凍結されているため、予約できません。"
    if sheet is None:
        if (
            event.reservations_open_until is not None
            and event.reservations_open_until <= now
        ):
            return "予約の受付は終了しています。"
        return None
    if sheet.frozen_at is not None and sheet.frozen_at <= now:
        return frozen_label
    if (
        sheet.reservations_open_until is not None
        and sheet.reservations_open_until <= now
    ):
        return "予約の受付は終了しています。"
    return None


def _require_registration_open(event):
    message = _registration_closed_message(event)
    if message:
        raise ValueError(message)


def _event_payment_method(club, event, requested, amount):
    """How a reservation is paid: "stripe", "cash", or "" when it is free.

    Priced events are card or pay-at-the-venue, whichever the event offers.
    """
    return resolve_payment_method(
        club=club,
        option=event.reservation_payment_options,
        requested=requested,
        amount=amount,
        subject="イベント",
    ) or ""


def _queue_confirmation(reservation_id):
    from .tasks_emails import send_event_reservation_confirmation_email

    def send(reservation_id=reservation_id):
        send_event_reservation_confirmation_email.delay(reservation_id)

    transaction.on_commit(send)


def _queue_start_email(start_token):
    from .tasks_emails import send_event_reservation_start_email

    transaction.on_commit(
        lambda token=start_token: (
            send_event_reservation_start_email.delay(token)
        )
    )


def _paid_result(reservation):
    return {
        "reservation_id": reservation.id,
        "success": True,
        "paid": True,
        "requires_checkout": False,
    }


_CARD_IN_PROGRESS_MESSAGE = (
    "このイベントの予約はカード決済の手続き中です。"
    "決済を完了するか、しばらくしてからもう一度お試しください。"
)


def _cash_result(reservation):
    return {
        "reservation_id": reservation.id,
        "success": True,
        "paid": False,
        "payment_method": "cash",
        "requires_checkout": False,
    }


def _email_sent_result(reservation):
    return {
        "reservation_id": reservation.id,
        "success": True,
        "email_sent": True,
        "paid": False,
        "requires_checkout": False,
    }


class EventReservationService:

    @staticmethod
    def create_member_reservation(
        *,
        event,
        member,
        price_id,
        terms_accepted=False,
        payment_method="",
        addon_ids=None,
    ):
        club = event.club

        if member.club_id != club.id or event.club_id != club.id:
            raise ValueError("このイベントは指定されたクラブに属していません。")

        if club.is_deleted:
            raise ValueError("このクラブは利用できません。")

        if (
            member.user_id == club.owner_id
            or member.owner_id == club.owner_id
        ):
            raise ValueError(
                "オーナーご自身が、ご自身のクラブに申し込む必要はありません。"
            )

        if not audience_allows(event, "member"):
            raise ValueError("このイベントは会員予約を受け付けていません。")

        _require_terms_accepted(event, terms_accepted)
        _require_upcoming(event)
        _require_registration_open(event)

        price = selected_event_price(event, price_id, "member")
        amount, price_name, selected_addons = quote_event_selection(price, addon_ids)
        _event_payment_method(club, event, payment_method, amount)

        if not member.full_name:
            raise ValueError("会員のお名前が登録されていません。")

        if not member.owner or not (member.owner.email or "").strip():
            raise ValueError(
                "会員アカウントにメールアドレスが登録されていません。"
            )

        email = member.owner.email.strip().lower()
        full_name = member.full_name.strip()
        phone_number = (member.phone_number or "").strip()
        from .discounts import calculate_age

        member_age = calculate_age(member.birth_date)
        member_gender = member.gender or ""
        reservation_key = member_reservation_key(event, member)
        now = timezone.now()
        hold_cutoff = hold_cutoff_at(now)

        with transaction.atomic():
            locked_event = (
                Event.objects
                .select_for_update()
                .get(id=event.id)
            )
            _require_upcoming(locked_event)
            _require_registration_open(locked_event)

            if not audience_allows(locked_event, "member"):
                raise ValueError("このイベントは会員予約を受け付けていません。")

            _require_terms_accepted(locked_event, terms_accepted)
            price = selected_event_price(locked_event, price_id, "member")
            amount, price_name, selected_addons = quote_event_selection(
                price,
                addon_ids,
            )
            method = _event_payment_method(
                club,
                locked_event,
                payment_method,
                amount,
            )
            pays_at_venue = method == "cash"

            from .reservation_cancel import (
                lock_reservation_for_booking,
                settle_canceled_card,
            )

            existing = settle_canceled_card(
                lock_reservation_for_booking(EventReservation, reservation_key)
            )
            if existing is not None and getattr(existing, "_reopened", False):
                return _paid_result(existing)

            reused = False
            open_checkout = None

            rebooking = existing is not None and existing.canceled

            if existing and not rebooking:
                if existing.status == EventReservation.Status.PAID:
                    if existing.is_deleted:
                        existing.is_deleted = False
                        existing.save(update_fields=["is_deleted"])

                    raise ValueError("このイベントはすでに予約済みです。")

                payment_view = read_stripe_payment(
                    existing,
                    club.stripe_account_id,
                    metadata_key="event_reservation_id",
                )
                if payment_view.paid:
                    record_stripe_payment(existing, payment_view)
                    _queue_confirmation(existing.id)
                    return _paid_result(existing)

                if payment_view.open_url:
                    same_person = same_checkout_person(
                        existing,
                        user=member.owner,
                        email=email,
                        full_name=full_name,
                    )
                    changed = checkout_content_changed(
                        existing,
                        amount=amount,
                        price_name=price_name,
                        payment_method=method,
                    ) or reservation_addon_signature(existing) != selected_addon_signature(
                        selected_addons
                    )
                    if same_person and not changed and not pays_at_venue:
                        open_checkout = payment_view
                    elif same_person:
                        expire_checkout_session(
                            club.stripe_account_id,
                            payment_view.session_id,
                        )
                        existing.stripe_checkout_session_id = None
                        existing.stripe_payment_intent_id = None
                        existing.save(
                            update_fields=[
                                "stripe_checkout_session_id",
                                "stripe_payment_intent_id",
                            ]
                        )
                        reused = True
                    else:
                        raise ValueError(_CARD_IN_PROGRESS_MESSAGE)
                elif not payment_view.confirmed_unpaid:
                    raise ValueError(
                        "決済の確認ができませんでした。"
                        "しばらくしてからもう一度お試しください。"
                    )
                else:
                    reused = True
            elif rebooking:
                reused = True

            assert_event_has_spots(
                event=locked_event,
                hold_cutoff=hold_cutoff,
                exclude_ids=[existing.id] if existing is not None else None,
            )

            if open_checkout is not None:
                if pays_at_venue:
                    raise ValueError(_CARD_IN_PROGRESS_MESSAGE)
                if existing.is_deleted:
                    existing.is_deleted = False
                    existing.save(update_fields=["is_deleted"])
                return {
                    "reservation_id": existing.id,
                    "checkout_session_id": open_checkout.session_id,
                    "checkout_url": open_checkout.open_url,
                    "requires_checkout": True,
                    "paid": False,
                    "success": True,
                }

            if reused and not rebooking:
                payment_view = read_stripe_payment(
                    existing,
                    club.stripe_account_id,
                    metadata_key="event_reservation_id",
                )
                if payment_view.paid:
                    record_stripe_payment(existing, payment_view)
                    _queue_confirmation(existing.id)
                    return _paid_result(existing)

                if payment_view.open_url:
                    if pays_at_venue:
                        raise ValueError(_CARD_IN_PROGRESS_MESSAGE)
                    if existing.is_deleted:
                        existing.is_deleted = False
                        existing.save(update_fields=["is_deleted"])
                    return {
                        "reservation_id": existing.id,
                        "checkout_session_id": payment_view.session_id,
                        "checkout_url": payment_view.open_url,
                        "requires_checkout": True,
                        "paid": False,
                        "success": True,
                    }

                if not payment_view.confirmed_unpaid:
                    raise ValueError(
                        "決済の確認ができませんでした。"
                        "しばらくしてからもう一度お試しください。"
                    )

            if reused:
                existing.is_deleted = False
                existing.event = locked_event
                existing.club = club
                existing.member = member
                existing.user = member.owner
                existing.reservation_type = EventReservation.ReservationType.MEMBER
                existing.payment_method = method
                existing.status = (
                    EventReservation.Status.PAID
                    if amount == 0 or pays_at_venue
                    else EventReservation.Status.UNPAID
                )
                existing.full_name = full_name
                existing.email = email
                existing.phone_number = phone_number
                existing.age = member_age
                existing.gender = member_gender or ""
                existing.amount = amount
                existing.price_name = price_name
                existing.currency = "jpy"
                existing.canceled = False
                existing.no_show = False
                existing.platform_fee_applied = False
                existing.refunded_at = None
                existing.refund_started_at = None
                existing.stripe_refund_id = None
                existing.net_yen = None
                existing.paid_at = now if amount == 0 else None
                existing.checkout_started_at = (
                    now if amount > 0 and not pays_at_venue else None
                )
                existing.stripe_checkout_session_id = None
                existing.stripe_payment_intent_id = None
                existing.confirmation_email_sent = False
                existing.save()
                write_reservation_addons(existing, selected_addons)
                existing._renew_stripe_key = True
                reservation = existing
            else:
                reservation = EventReservation.objects.create(
                    event=locked_event,
                    club=club,
                    member=member,
                    user=member.owner,
                    reservation_type=EventReservation.ReservationType.MEMBER,
                    payment_method=method,
                    status=(
                        EventReservation.Status.PAID
                        if amount == 0 or pays_at_venue
                        else EventReservation.Status.UNPAID
                    ),
                    full_name=full_name,
                    email=email,
                    phone_number=phone_number,
                    age=member_age,
                    gender=member_gender or "",
                    amount=amount,
                    price_name=price_name,
                    currency="jpy",
                    reservation_key=reservation_key,
                    paid_at=now if amount == 0 else None,
                    checkout_started_at=(
                        now if amount > 0 and not pays_at_venue else None
                    ),
                )
                write_reservation_addons(reservation, selected_addons)

        if amount == 0:
            _queue_confirmation(reservation.id)
            return _paid_result(reservation)

        if pays_at_venue:
            _queue_confirmation(reservation.id)
            return _cash_result(reservation)

        try:
            charged = _charge_member_off_session(
                reservation=reservation,
                club=club,
                member=member,
                event=locked_event,
                # Checkout below uses the plain key, so a refused card
                # can still open Checkout.
                idempotency_key=(
                    f"event_member_{reservation.id}"
                    + (
                        f"_{int((reservation.checkout_started_at or timezone.now()).timestamp())}"
                        if getattr(reservation, "_renew_stripe_key", False)
                        else ""
                    )
                    + "_card"
                ),
            )
            if charged:
                return charged

            stripe_key = f"event_member_{reservation.id}"
            if getattr(reservation, "_renew_stripe_key", False):
                started = reservation.checkout_started_at or timezone.now()
                stripe_key = f"{stripe_key}_{int(started.timestamp())}"

            session = _create_checkout_session(
                reservation=reservation,
                club=club,
                event=locked_event,
                customer_email=email,
                idempotency_key=stripe_key,
            )
        except Exception:
            if not getattr(reservation, "_renew_stripe_key", False):
                reservation.delete()
            raise

        reservation.stripe_checkout_session_id = session.id
        reservation.save(update_fields=["stripe_checkout_session_id"])

        return {
            "reservation_id": reservation.id,
            "checkout_session_id": session.id,
            "checkout_url": session.url,
            "requires_checkout": True,
            "paid": False,
            "success": True,
        }

    @staticmethod
    def create_visitor_reservation(
        *,
        event,
        full_name,
        email,
        phone_number="",
        user=None,
        price_id=None,
        terms_accepted=False,
        payment_method="",
        age=None,
        gender="",
        addon_ids=None,
    ):
        from .visitor_booking import (
            assert_event_booking_auth,
            create_result_from_begin,
            event_booking_confirm,
        )
        from .reservation_person import parse_required_age_gender

        club = event.club

        if club.is_deleted:
            raise ValueError("このクラブは利用できません。")

        if user is not None and user.id == club.owner_id:
            raise ValueError(
                "オーナーご自身が、ご自身のクラブに申し込む必要はありません。"
            )

        assert_event_booking_auth(event, user)

        if not audience_allows(event, "visitor"):
            raise ValueError("このイベントは一般予約を受け付けていません。")

        _require_terms_accepted(event, terms_accepted)
        _require_upcoming(event)
        _require_registration_open(event)

        full_name = " ".join(
            str(full_name or "").replace("\u3000", " ").strip().split()
        )
        phone_number = (phone_number or "").strip()

        if not full_name:
            raise ValueError("お名前を入力してください。")

        age, gender = parse_required_age_gender(age, gender)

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

        price = selected_event_price(event, price_id, "visitor")
        amount, price_name, selected_addons = quote_event_selection(price, addon_ids)
        method = _event_payment_method(club, event, payment_method, amount)
        reservation_key = visitor_reservation_key(event, email)
        instant = event_booking_confirm(event) == "instant"
        resume_checkout = False
        replace_checkout = False

        try:
            with transaction.atomic():
                token, reservation = _save_visitor_reservation(
                    event=event,
                    club=club,
                    full_name=full_name,
                    email=email,
                    phone_number=phone_number,
                    user=user,
                    price_id=price_id,
                    reservation_key=reservation_key,
                    terms_accepted=terms_accepted,
                    payment_method=payment_method,
                    age=age,
                    gender=gender,
                    addon_ids=addon_ids,
                )
                if getattr(reservation, "_reopened", False):
                    return _paid_result(reservation)
                resume_checkout = (
                    reservation.status == EventReservation.Status.UNPAID
                    and hold_is_active(reservation, hold_cutoff_at())
                )
                if resume_checkout and not same_checkout_person(
                    reservation,
                    user=user,
                    email=email,
                    full_name=full_name,
                ):
                    raise ValueError(
                        "このイベントの予約はお支払い手続き中です。"
                        "メールのリンクからお支払いを続けてください。"
                    )
                replace_checkout = resume_checkout and (
                    checkout_content_changed(
                        reservation,
                        amount=amount,
                        price_name=price_name,
                        payment_method=method,
                    )
                    or reservation_addon_signature(reservation)
                    != selected_addon_signature(selected_addons)
                )
                if not instant and not resume_checkout:
                    _queue_start_email(token)
        except IntegrityError:
            existing = (
                EventReservation.objects
                .filter(reservation_key=reservation_key)
                .first()
            )
            if existing and existing.start_token:
                if instant:
                    return _finish_event_visitor_instant(
                        existing.start_token,
                        existing.id,
                        charge_user=user,
                    )
                _queue_start_email(existing.start_token)
                return _email_sent_result(existing)
            raise ValueError(
                "このイベントの予約処理がすでに開始されています。"
            )

        if replace_checkout:
            if _revise_event_checkout(
                reservation,
                club,
                amount=amount,
                price_name=price_name,
                payment_method=method,
                full_name=full_name,
                phone_number=phone_number,
                age=age,
                gender=gender,
                selected_addons=selected_addons,
            ):
                raise ValueError("このイベントはすでに予約済みです。")
            return _finish_event_visitor_instant(
                token,
                reservation.id,
                force_new=True,
                charge_user=user,
            )
        if instant or resume_checkout:
            return _finish_event_visitor_instant(
                token,
                reservation.id,
                charge_user=user,
            )
        return _email_sent_result(reservation)


def _revise_event_checkout(
    reservation,
    club,
    *,
    amount,
    price_name,
    payment_method,
    full_name,
    phone_number,
    age=None,
    gender="",
    selected_addons=None,
):
    from .reservation_checkout_recovery import (
        expire_checkout_session,
        read_stripe_payment,
        record_stripe_payment,
    )

    session_id = reservation.stripe_checkout_session_id
    if session_id and club.stripe_account_id:
        view = read_stripe_payment(
            reservation,
            club.stripe_account_id,
            metadata_key="event_reservation_id",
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
    reservation.age = age
    reservation.gender = gender or ""
    reservation.stripe_checkout_session_id = None
    reservation.stripe_payment_intent_id = None
    reservation.save(
        update_fields=[
            "amount",
            "price_name",
            "payment_method",
            "full_name",
            "phone_number",
            "age",
            "gender",
            "stripe_checkout_session_id",
            "stripe_payment_intent_id",
        ]
    )
    write_reservation_addons(reservation, selected_addons or [])
    return False


def _finish_event_visitor_instant(
    start_token,
    reservation_id,
    force_new=False,
    charge_user=None,
):
    from .visitor_booking import create_result_from_begin

    try:
        begin_result = EventStartService.begin(
            start_token,
            force_new=force_new,
            charge_user=charge_user,
        )
    except EventStartError as exc:
        raise ValueError(exc.message) from exc
    return create_result_from_begin(
        begin_result=begin_result,
        reservation_id=reservation_id,
    )


def _save_visitor_reservation(
    *,
    event,
    club,
    full_name,
    email,
    phone_number,
    user,
    price_id,
    reservation_key,
    terms_accepted=False,
    payment_method="",
    age=None,
    gender="",
    addon_ids=None,
):
    now = timezone.now()
    hold_cutoff = hold_cutoff_at(now)

    locked_event = Event.objects.select_for_update().get(id=event.id)
    _require_upcoming(locked_event)
    _require_registration_open(locked_event)

    if not audience_allows(locked_event, "visitor"):
        raise ValueError("このイベントは一般予約を受け付けていません。")

    _require_terms_accepted(locked_event, terms_accepted)
    price = selected_event_price(locked_event, price_id, "visitor")
    amount, price_name, selected_addons = quote_event_selection(price, addon_ids)
    method = _event_payment_method(
        club,
        locked_event,
        payment_method,
        amount,
    )

    from .reservation_cancel import (
        lock_reservation_for_booking,
        settle_canceled_card,
    )

    existing = settle_canceled_card(
        lock_reservation_for_booking(EventReservation, reservation_key)
    )
    if existing is not None and getattr(existing, "_reopened", False):
        return existing.start_token, existing

    if existing:
        if existing.status == EventReservation.Status.PAID and not existing.canceled:
            if existing.is_deleted:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted"])

            raise ValueError("このイベントはすでに予約済みです。")

        revived = False
        if not existing.canceled:
            revived = existing.is_deleted
        if revived:
            payment_view = read_stripe_payment(
                existing,
                club.stripe_account_id,
                metadata_key="event_reservation_id",
            )
            if payment_view.paid:
                record_stripe_payment(existing, payment_view)
                _queue_confirmation(existing.id)
                raise ValueError("このイベントはすでに予約済みです。")
            assert_event_has_spots(
                event=locked_event,
                hold_cutoff=hold_cutoff,
            )
            if payment_view.open_url and existing.start_token:
                existing.is_deleted = False
                existing.save(update_fields=["is_deleted"])
                return existing.start_token, existing
            if payment_view.open_url:
                raise ValueError(
                    "このイベントの予約はお支払い手続き中です。"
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
            and existing.status == EventReservation.Status.UNPAID
            and hold_is_active(existing, hold_cutoff)
        ):
            if existing.start_token:
                return existing.start_token, existing
            raise ValueError(
                "このイベントの予約はお支払い手続き中です。"
                "メールのリンクからお支払いを続けてください。"
            )

        if (
            not revived
            and not existing.canceled
            and existing.status == EventReservation.Status.NOT_STARTED
            and existing.start_token
            and request_is_fresh(existing, now)
        ):
            existing.full_name = full_name
            existing.phone_number = phone_number
            existing.age = age
            existing.gender = gender or ""
            existing.amount = amount
            existing.payment_method = method
            existing.price_name = price_name
            existing.user = user
            existing.requested_at = now
            existing.event = locked_event
            existing.save(
                update_fields=[
                    "full_name",
                    "phone_number",
                    "age",
                    "gender",
                    "amount",
                    "payment_method",
                    "price_name",
                    "user",
                    "requested_at",
                    "event",
                ]
            )
            write_reservation_addons(existing, selected_addons)
            return existing.start_token, existing

        assert_event_has_spots(
            event=locked_event,
            hold_cutoff=hold_cutoff,
            exclude_ids=[existing.id],
        )

        token = secrets.token_urlsafe(32)
        existing.event = locked_event
        existing.club = club
        existing.user = user
        existing.member = None
        existing.payment_method = method
        existing.reservation_type = EventReservation.ReservationType.VISITOR
        existing.status = EventReservation.Status.NOT_STARTED
        existing.full_name = full_name
        existing.email = email
        existing.phone_number = phone_number
        existing.age = age
        existing.gender = gender or ""
        existing.amount = amount
        existing.price_name = price_name
        existing.currency = "jpy"
        existing.start_token = token
        existing.requested_at = now
        existing.checkout_started_at = None
        existing.stripe_checkout_session_id = None
        existing.stripe_payment_intent_id = None
        existing.paid_at = None
        existing.canceled = False
        existing.no_show = False
        existing.confirmation_email_sent = False
        existing.platform_fee_applied = False
        existing.refunded_at = None
        existing.refund_started_at = None
        existing.stripe_refund_id = None
        existing.net_yen = None
        existing.save()
        write_reservation_addons(existing, selected_addons)
        return token, existing

    assert_event_has_spots(
        event=locked_event,
        hold_cutoff=hold_cutoff,
    )

    token = secrets.token_urlsafe(32)
    reservation = EventReservation.objects.create(
        event=locked_event,
        club=club,
        member=None,
        user=user,
        payment_method=method,
        reservation_type=EventReservation.ReservationType.VISITOR,
        status=EventReservation.Status.NOT_STARTED,
        full_name=full_name,
        email=email,
        phone_number=phone_number,
        age=age,
        gender=gender or "",
        amount=amount,
        price_name=price_name,
        currency="jpy",
        reservation_key=reservation_key,
        start_token=token,
        requested_at=now,
    )
    write_reservation_addons(reservation, selected_addons)
    return token, reservation


def _charge_member_off_session(
    *,
    reservation,
    club,
    member,
    event,
    idempotency_key,
):
    """Pay with the owner's default card, or None to open Checkout."""
    if not member.owner_id:
        return None

    get_or_create_stripe_customer(member.owner, club)

    charge_amount = persisted_charge_amount(reservation)
    payment_intent = charge_default_card(
        member.owner,
        club,
        amount=charge_amount,
        currency=reservation.currency,
        metadata={
            "event_reservation_id": str(reservation.id),
            "club_id": str(club.id),
            "event_id": str(event.id),
            "member_id": str(member.id),
            "reservation_type": "member",
            "kind": "event",
        },
        idempotency_key=idempotency_key,
    )
    if payment_intent is None:
        return None

    return _mark_paid_by_saved_card(reservation, payment_intent)


def _mark_paid_by_saved_card(reservation, payment_intent):
    reservation.status = EventReservation.Status.PAID
    reservation.paid_at = timezone.now()
    reservation.stripe_payment_intent_id = payment_intent.id
    reservation.is_deleted = False
    reservation.save(
        update_fields=[
            "status",
            "paid_at",
            "stripe_payment_intent_id",
            "is_deleted",
        ]
    )
    from .service_member_income import persist_reservation_net

    persist_reservation_net(reservation)
    _queue_confirmation(reservation.id)
    result = _paid_result(reservation)
    result["payment_intent_id"] = payment_intent.id
    return result


def _create_checkout_session(
    *,
    reservation,
    club,
    event,
    customer_email,
    idempotency_key,
):
    stripe_customer = None
    if reservation.user_id:
        stripe_customer = get_or_create_stripe_customer(
            reservation.user,
            club,
        )

    session_kwargs = {
        "mode": "payment",
        "payment_method_types": ["card"],
        "expires_at": int(
            (
                timezone.now()
                + timedelta(minutes=STRIPE_CHECKOUT_MINUTES)
            ).timestamp()
        ),
        "line_items": [
            {
                "price_data": {
                    "currency": reservation.currency or "jpy",
                    "product_data": {
                        "name": _checkout_product_name(event, reservation),
                    },
                    "unit_amount": persisted_charge_amount(reservation),
                },
                "quantity": 1,
            }
        ],
        "metadata": {
            "event_reservation_id": str(reservation.id),
            "club_id": str(club.id),
            "event_id": str(event.id),
            "reservation_type": reservation.reservation_type,
            "kind": "event",
        },
        "success_url": (
            f"https://{club.subdomain}.kaibaru.jp/"
            f"?event_reservation=success"
            f"&event_reservation_id={reservation.id}"
        ),
        "cancel_url": (
            f"https://{club.subdomain}.kaibaru.jp/"
            f"?event_reservation=cancel"
            f"&event_reservation_id={reservation.id}"
        ),
        "stripe_account": club.stripe_account_id,
        "idempotency_key": idempotency_key[:255],
    }
    event_fee = platform_fee_kwargs(
        session_kwargs["line_items"][0]["price_data"]["unit_amount"]
    )
    if event_fee:
        session_kwargs["payment_intent_data"] = event_fee

    if stripe_customer:
        session_kwargs["customer"] = stripe_customer.stripe_customer_id
        session_kwargs.update(
            saved_card_checkout_options(stripe_customer.stripe_customer_id)
        )
    else:
        session_kwargs["customer_email"] = customer_email

    return stripe.checkout.Session.create(**session_kwargs)


def complete_paid_event_checkout(
    *,
    reservation_id,
    session_id,
    payment_intent_id,
    account_id,
):
    with transaction.atomic():
        reservation = (
            EventReservation.objects
            .select_for_update()
            .select_related("club", "event")
            .filter(id=reservation_id)
            .first()
        )

        if reservation is None:
            logger.error(
                "[EVENT CHECKOUT] Missing reservation=%s session=%s",
                reservation_id,
                session_id,
            )
            return

        if reservation.club.stripe_account_id != account_id:
            logger.error(
                "[EVENT CHECKOUT] Account mismatch reservation=%s "
                "session=%s account=%s",
                reservation.id,
                session_id,
                account_id,
            )
            return

        if (
            reservation.stripe_checkout_session_id
            and reservation.stripe_checkout_session_id != session_id
            and not reservation.is_deleted
        ):
            logger.error(
                "[EVENT CHECKOUT] Session mismatch reservation=%s "
                "expected=%s actual=%s",
                reservation.id,
                reservation.stripe_checkout_session_id,
                session_id,
            )
            return

        if reservation.canceled:
            reservation.canceled = False
            update_fields = ["canceled"]
            reservation.save(update_fields=update_fields)

        if reservation.status == EventReservation.Status.PAID:
            if reservation.is_deleted:
                reservation.is_deleted = False
                reservation.stripe_checkout_session_id = session_id
                update_fields = [
                    "is_deleted",
                    "stripe_checkout_session_id",
                ]
                if payment_intent_id:
                    reservation.stripe_payment_intent_id = payment_intent_id
                    update_fields.append("stripe_payment_intent_id")
                reservation.save(update_fields=update_fields)
            return

        reservation.status = EventReservation.Status.PAID
        reservation.paid_at = timezone.now()
        reservation.is_deleted = False
        reservation.stripe_checkout_session_id = session_id
        update_fields = [
            "status",
            "paid_at",
            "is_deleted",
            "stripe_checkout_session_id",
        ]
        if payment_intent_id:
            reservation.stripe_payment_intent_id = payment_intent_id
            update_fields.append("stripe_payment_intent_id")
        reservation.save(update_fields=update_fields)

    from .service_member_income import persist_reservation_net

    persist_reservation_net(reservation)
    _queue_confirmation(reservation.id)


def _revive_deleted_event_reservation(reservation, club):
    if not reservation.is_deleted:
        return

    if reservation.status == EventReservation.Status.PAID:
        reservation.is_deleted = False
        reservation.save(update_fields=["is_deleted"])
        return

    view = read_stripe_payment(
        reservation,
        club.stripe_account_id,
        metadata_key="event_reservation_id",
    )
    if view.paid:
        record_stripe_payment(reservation, view)
        _queue_confirmation(reservation.id)
        return

    if not view.confirmed_unpaid and not view.open_url:
        raise EventStartError(
            "決済の確認ができませんでした。"
            "しばらくしてからもう一度お試しください。",
            retryable=True,
        )

    reservation.is_deleted = False
    reservation.save(update_fields=["is_deleted"])


class EventStartService:

    @staticmethod
    def booker(token):
        """The account that made the booking and its club, or (None, None)."""
        reservation = _load_start(token)

        if reservation is None:
            return None, None

        return reservation.user_id, reservation.club

    @staticmethod
    def preview(token):
        reservation = _load_start(token)
        if reservation is None:
            return {"mode": "invalid"}

        page = _start_page(reservation)
        if reservation.status == EventReservation.Status.PAID:
            return {"mode": "done", **page}

        message = _start_unusable_reason(reservation)
        if message:
            return {"mode": "error", "message": message, **page}

        return {"mode": "ready", **page}

    @staticmethod
    def begin(token, force_new=False, charge_user=None):
        """Open the payment step.

        charge_user is the logged-in booker making the request. With a
        default card on file they are charged here and no Checkout opens.
        Links opened from an email never pass it.
        """
        prepared = _prepare_start(token, force_new=force_new)

        if prepared["action"] == "done":
            return _public_start_result(prepared)

        if prepared["action"] == "reuse":
            checkout_url = _reusable_checkout_url(
                club=prepared["club"],
                session_id=prepared["session_id"],
            )
            if checkout_url:
                return {"redirect_url": checkout_url}
            prepared = _prepare_start(token, force_new=True)
            if prepared["action"] == "done":
                return _public_start_result(prepared)

        try:
            if (
                charge_user is not None
                and _charge_start_with_saved_card(prepared, charge_user)
            ):
                return {"mode": "done"}
            checkout_url = _open_event_checkout(prepared)
        except EventStartError:
            raise
        except Exception:
            logger.exception(
                "Failed to start event checkout token=%s",
                prepared.get("token"),
            )
            _expire_event_session(prepared)
            _restore_event_reservation(prepared.get("previous"))
            raise EventStartError(
                "決済ページを作成できませんでした。"
                "しばらくしてからもう一度お試しください。",
                retryable=True,
            )

        return {"redirect_url": checkout_url}


def _checkout_product_name(event, reservation):
    title = event.title or "イベント"
    parts = [title]
    if reservation.price_name:
        parts.append(reservation.price_name)
    addon_names = [addon.name for addon in reservation.addons.all()]
    if addon_names:
        parts.append("、".join(addon_names))
    return " / ".join(parts)[:250]


def _load_start(token):
    if not token:
        return None
    return (
        EventReservation.objects
        .select_related("event", "club", "club__owner")
        .prefetch_related("addons")
        .filter(start_token=token)
        .first()
    )


def _start_page(reservation):
    from .club_language import is_english

    event = reservation.event
    club = reservation.club
    english = is_english(club)
    is_free = reservation.amount == 0
    is_cash = not is_free and reservation.payment_method == "cash"
    return {
        "english": english,
        "club_name": club.title or club.subdomain or ("the club" if english else "クラブ"),
        "event_title": event.title,
        "when_text": format_event_when(event, "en" if english else "ja"),
        "person_name": reservation.full_name,
        "price_name": reservation.price_name,
        "addon_text": event_addon_text(reservation, english),
        "total_amount": reservation.amount,
        "is_free": is_free,
        "is_cash": is_cash,
        "home_url": f"https://{club_public_host(club)}/",
        "home_host": club_public_host(club),
        "continue_label": (
            ("Confirm booking" if is_free or is_cash else "Continue to payment")
            if english
            else ("予約を確定する" if is_free or is_cash else "支払いへ進む")
        ),
    }


def _public_start_result(prepared):
    return {
        key: value
        for key, value in prepared.items()
        if key not in {"action", "club", "reservation", "previous", "token"}
    } | {"mode": "done"}


def _start_unusable_reason(reservation):
    now = timezone.now()
    event = reservation.event

    if event.canceled_at:
        return "このイベントは中止になりました。"

    if event.starts_at <= now:
        return "このイベントの予約受付は終了しています。"

    if not audience_allows(event, "visitor"):
        return "このイベントは一般予約を受け付けていません。"

    closed = _registration_closed_message(event, now)
    if closed:
        return closed

    if (
        reservation.status == EventReservation.Status.NOT_STARTED
        and not request_is_fresh(reservation, now)
    ):
        return (
            "このリンクの有効期限が切れています。"
            "もう一度お申し込みください。"
        )

    return None


def _prepare_start(token, force_new=False):
    preview = _load_start(token)
    if preview is None:
        raise EventStartError("このリンクは無効です。")

    with transaction.atomic():
        event = Event.objects.select_for_update().get(id=preview.event_id)
        reservation = (
            EventReservation.objects
            .select_for_update()
            .get(start_token=token)
        )
        club = reservation.club
        reservation.event = event
        page = _start_page(reservation)
        _revive_deleted_event_reservation(reservation, club)

        if reservation.status == EventReservation.Status.PAID:
            return {"action": "done", **page}

        message = _start_unusable_reason(reservation)
        if message:
            raise EventStartError(message)

        now = timezone.now()
        hold_cutoff = hold_cutoff_at(now)

        try:
            assert_event_has_spots(
                event=event,
                hold_cutoff=hold_cutoff,
                exclude_ids=[reservation.id],
            )
        except ValueError as exc:
            raise EventStartError(str(exc), retryable=True) from exc

        if reservation.amount == 0:
            reservation.status = EventReservation.Status.PAID
            reservation.paid_at = now
            reservation.is_deleted = False
            reservation.save(
                update_fields=["status", "paid_at", "is_deleted"]
            )
            _queue_confirmation(reservation.id)
            return {"action": "done", **page}

        if page["is_cash"]:
            if "cash" not in allowed_payment_methods(
                club, event.reservation_payment_options
            ):
                raise EventStartError(
                    "このイベントでは現地でのお支払いを"
                    "利用できなくなりました。もう一度お申し込みください。"
                )
            # Confirmed now; paid_at stays empty until the cash is received.
            reservation.status = EventReservation.Status.PAID
            reservation.is_deleted = False
            reservation.save(update_fields=["status", "is_deleted"])
            _queue_confirmation(reservation.id)
            return {"action": "done", **page}

        if not club.stripe_account_id:
            raise EventStartError(
                "このクラブではオンライン決済が設定されていません。"
            )

        if (
            not force_new
            and reservation.status == EventReservation.Status.UNPAID
            and hold_is_active(reservation, hold_cutoff)
            and reservation.stripe_checkout_session_id
        ):
            return {
                "action": "reuse",
                "session_id": reservation.stripe_checkout_session_id,
                "club": club,
                "token": token,
                **page,
            }

        if (
            not force_new
            and reservation.status == EventReservation.Status.UNPAID
            and hold_is_active(reservation, hold_cutoff)
            and not reservation.stripe_checkout_session_id
            and now - (
                reservation.checkout_started_at or reservation.created_at
            ) < timedelta(seconds=CHECKOUT_CREATE_GRACE_SECONDS)
        ):
            raise EventStartError(
                "決済ページを準備しています。数秒後にもう一度開いてください。",
                retryable=True,
            )

        previous = {
            "id": reservation.id,
            "status": reservation.status,
            "checkout_started_at": reservation.checkout_started_at,
            "stripe_checkout_session_id": (
                reservation.stripe_checkout_session_id
            ),
        }
        reservation.status = EventReservation.Status.UNPAID
        reservation.checkout_started_at = now
        reservation.stripe_checkout_session_id = None
        reservation.payment_method = "stripe"
        reservation.save(
            update_fields=[
                "status",
                "checkout_started_at",
                "stripe_checkout_session_id",
                "payment_method",
            ]
        )

        return {
            "action": "create",
            "previous": previous,
            "reservation_id": reservation.id,
            "club": club,
            "event": event,
            "started_at": now,
            "token": token,
            **page,
        }


def _charge_start_with_saved_card(prepared, user):
    reservation = EventReservation.objects.get(id=prepared["reservation_id"])
    if reservation.user_id != user.id:
        return False

    club = prepared["club"]
    event = prepared["event"]
    payment_intent = charge_default_card(
        user,
        club,
        amount=persisted_charge_amount(reservation),
        currency=reservation.currency or "jpy",
        metadata={
            "event_reservation_id": str(reservation.id),
            "club_id": str(club.id),
            "event_id": str(event.id),
            "reservation_type": reservation.reservation_type,
            "kind": "event",
        },
        idempotency_key=(
            f"event_start_{prepared['token']}_"
            f"{int(prepared['started_at'].timestamp())}_card"
        ),
    )
    if payment_intent is None:
        return False

    _mark_paid_by_saved_card(reservation, payment_intent)
    return True


def _open_event_checkout(prepared):
    reservation = EventReservation.objects.get(id=prepared["reservation_id"])
    session = _create_checkout_session(
        reservation=reservation,
        club=prepared["club"],
        event=prepared["event"],
        customer_email=reservation.email,
        idempotency_key=(
            f"event_start_{prepared['token']}_"
            f"{int(prepared['started_at'].timestamp())}"
        ),
    )
    prepared["session"] = session
    updated = EventReservation.objects.filter(
        id=reservation.id,
        status=EventReservation.Status.UNPAID,
    ).update(stripe_checkout_session_id=session.id)

    if updated != 1:
        raise RuntimeError("Event reservation changed before checkout was saved.")

    return session.url


def _expire_event_session(prepared):
    session = prepared.get("session")
    club = prepared.get("club")
    if session is None or club is None or not club.stripe_account_id:
        return
    try:
        stripe.checkout.Session.expire(
            session.id,
            stripe_account=club.stripe_account_id,
        )
    except Exception:
        logger.exception("Failed to expire event checkout session %s", session.id)


def _restore_event_reservation(previous):
    if not previous:
        return
    EventReservation.objects.filter(id=previous["id"]).update(
        status=previous["status"],
        checkout_started_at=previous["checkout_started_at"],
        stripe_checkout_session_id=previous["stripe_checkout_session_id"],
    )


def _reusable_checkout_url(*, club, session_id):
    session = stripe.checkout.Session.retrieve(
        session_id,
        stripe_account=club.stripe_account_id,
    )
    if session.status == "open" and session.url:
        return session.url
    return None


class EventReservationPaymentReconciler:
    HOLD_MINUTES = RESERVATION_HOLD_MINUTES
    TERMINAL_PAYMENT_INTENT_FAILURE_STATUSES = {
        "requires_payment_method",
        "canceled",
    }
    NON_TERMINAL_PAYMENT_INTENT_STATUSES = {
        "requires_confirmation",
        "requires_action",
        "processing",
        "requires_capture",
    }
    CHECKOUT_EXPIRED_STATUS = "expired"

    @classmethod
    def reconcile_old_unpaid_reservations(cls):
        now = timezone.now()
        cutoff = now - timedelta(minutes=cls.HOLD_MINUTES)
        hold_expired = Q(checkout_started_at__lt=cutoff) | Q(
            checkout_started_at__isnull=True,
            created_at__lt=cutoff,
        )
        reservations = (
            EventReservation.objects
            .filter(
                status=EventReservation.Status.UNPAID,
                is_deleted=False,
                payment_method="stripe",
                reservation_type__in=[
                    EventReservation.ReservationType.MEMBER,
                    EventReservation.ReservationType.VISITOR,
                ],
            )
            .filter(hold_expired)
            .select_related("club")
            .order_by("created_at", "id")
        )

        checked = paid = deleted = waiting = skipped = failed = 0
        logger.info("[EVENT RESERVATION RECONCILE] Starting scan cutoff=%s", cutoff)

        for reservation in reservations:
            checked += 1
            try:
                result = cls.reconcile_reservation(reservation_id=reservation.id)
                if result == "paid":
                    paid += 1
                elif result == "deleted":
                    deleted += 1
                elif result == "waiting":
                    waiting += 1
                elif result == "skipped":
                    skipped += 1
                else:
                    failed += 1
            except EventReservation.DoesNotExist:
                skipped += 1
            except Exception:
                failed += 1
                logger.exception(
                    "[EVENT RESERVATION RECONCILE] Unexpected error reservation=%s",
                    reservation.id,
                )

        logger.info(
            "[EVENT RESERVATION RECONCILE] Finished checked=%s paid=%s "
            "deleted=%s waiting=%s skipped=%s failed=%s",
            checked,
            paid,
            deleted,
            waiting,
            skipped,
            failed,
        )
        return {
            "checked": checked,
            "paid": paid,
            "deleted": deleted,
            "waiting": waiting,
            "skipped": skipped,
            "failed": failed,
        }

    @classmethod
    def reconcile_reservation(cls, *, reservation_id):
        with transaction.atomic():
            reservation = (
                EventReservation.objects
                .select_for_update()
                .select_related("club")
                .get(id=reservation_id)
            )

            if reservation.status == EventReservation.Status.PAID:
                return "skipped"

            if reservation.status != EventReservation.Status.UNPAID:
                return "skipped"

            if reservation.payment_method != "stripe":
                return "skipped"

            club = reservation.club
            if not club or not club.stripe_account_id:
                logger.warning(
                    "[EVENT RESERVATION RECONCILE] Reservation=%s has no "
                    "Stripe account. Leaving unchanged.",
                    reservation.id,
                )
                return "failed"

            cutoff = timezone.now() - timedelta(minutes=cls.HOLD_MINUTES)
            started_at = reservation.checkout_started_at or reservation.created_at
            if started_at >= cutoff:
                return "skipped"

            if (
                reservation.reservation_type
                == EventReservation.ReservationType.VISITOR
                or reservation.stripe_checkout_session_id
            ):
                return cls._reconcile_checkout(reservation=reservation, club=club)

            return cls._reconcile_payment_intent(
                reservation=reservation,
                club=club,
            )

    @classmethod
    def _abandon(cls, reservation, club):
        soft_delete_reservation(reservation)
        view = read_stripe_payment(
            reservation,
            club.stripe_account_id,
            metadata_key="event_reservation_id",
        )
        if view.paid:
            cls._mark_paid(
                reservation,
                session_id=view.session_id,
                payment_intent_id=view.payment_intent_id,
            )
            return "paid"
        return "deleted"

    @classmethod
    def _mark_paid(cls, reservation, *, session_id=None, payment_intent_id=None):
        if reservation.canceled:
            reservation.canceled = False
        reservation.status = EventReservation.Status.PAID
        reservation.paid_at = timezone.now()
        reservation.is_deleted = False
        update_fields = ["status", "paid_at", "is_deleted", "canceled"]
        if session_id:
            reservation.stripe_checkout_session_id = session_id
            update_fields.append("stripe_checkout_session_id")
        if payment_intent_id:
            reservation.stripe_payment_intent_id = payment_intent_id
            update_fields.append("stripe_payment_intent_id")
        reservation.save(update_fields=update_fields)
        from .service_member_income import persist_reservation_net

        persist_reservation_net(reservation)
        _queue_confirmation(reservation.id)

    @classmethod
    def _reconcile_payment_intent(cls, *, reservation, club):
        payment_intent = None

        if reservation.stripe_payment_intent_id:
            try:
                payment_intent = stripe.PaymentIntent.retrieve(
                    reservation.stripe_payment_intent_id,
                    stripe_account=club.stripe_account_id,
                )
            except stripe.error.InvalidRequestError:
                payment_intent = None
            except stripe.error.StripeError:
                logger.exception(
                    "[EVENT RESERVATION RECONCILE] Stripe error retrieving "
                    "PaymentIntent reservation=%s",
                    reservation.id,
                )
                return "failed"

        if payment_intent is None:
            try:
                search_result = stripe.PaymentIntent.search(
                    query=(
                        "metadata['event_reservation_id']:"
                        f"'{reservation.id}'"
                    ),
                    limit=10,
                    stripe_account=club.stripe_account_id,
                )
            except stripe.error.StripeError:
                logger.exception(
                    "[EVENT RESERVATION RECONCILE] Could not search "
                    "PaymentIntents reservation=%s",
                    reservation.id,
                )
                return "failed"

            matches = list(search_result.data)
            paid = [item for item in matches if item.status == "succeeded"]
            chosen = paid or matches
            if chosen:
                payment_intent = max(chosen, key=lambda item: item.created)

        if payment_intent is None:
            started_at = reservation.checkout_started_at or reservation.created_at
            if may_still_appear(started_at):
                return "waiting"
            return cls._abandon(reservation, club)

        if payment_intent.status == "succeeded":
            cls._mark_paid(
                reservation,
                payment_intent_id=payment_intent.id,
            )
            return "paid"

        if payment_intent.status in cls.TERMINAL_PAYMENT_INTENT_FAILURE_STATUSES:
            return cls._abandon(reservation, club)

        if payment_intent.status in cls.NON_TERMINAL_PAYMENT_INTENT_STATUSES:
            if reservation.stripe_payment_intent_id != payment_intent.id:
                reservation.stripe_payment_intent_id = payment_intent.id
                reservation.save(update_fields=["stripe_payment_intent_id"])
            return "waiting"

        logger.warning(
            "[EVENT RESERVATION RECONCILE] PaymentIntent=%s unknown status=%s "
            "reservation=%s",
            payment_intent.id,
            payment_intent.status,
            reservation.id,
        )
        return "waiting"

    @classmethod
    def _reconcile_checkout(cls, *, reservation, club):
        checkout_session = None

        if reservation.stripe_checkout_session_id:
            try:
                checkout_session = stripe.checkout.Session.retrieve(
                    reservation.stripe_checkout_session_id,
                    stripe_account=club.stripe_account_id,
                )
            except stripe.error.InvalidRequestError:
                checkout_session = None
            except stripe.error.StripeError:
                logger.exception(
                    "[EVENT RESERVATION RECONCILE] Stripe error retrieving "
                    "Checkout Session reservation=%s",
                    reservation.id,
                )
                return "failed"

        if checkout_session is None:
            try:
                sessions = stripe.checkout.Session.list(
                    limit=100,
                    stripe_account=club.stripe_account_id,
                )
            except stripe.error.StripeError:
                logger.exception(
                    "[EVENT RESERVATION RECONCILE] Could not list Checkout "
                    "Sessions reservation=%s",
                    reservation.id,
                )
                return "failed"

            matching = []
            for session in sessions.auto_paging_iter():
                metadata = session.get("metadata", {}) or {}
                if str(metadata.get("event_reservation_id")) == str(reservation.id):
                    matching.append(session)

            paid_sessions = [
                session
                for session in matching
                if session.get("payment_status") == "paid"
            ]
            pool = paid_sessions or matching
            if pool:
                checkout_session = max(
                    pool,
                    key=lambda session: session.get("created", 0),
                )

        if checkout_session is None:
            # No Checkout at all: a saved card may have been charged.
            return cls._reconcile_payment_intent(
                reservation=reservation,
                club=club,
            )

        session_id = checkout_session.id
        session_status = checkout_session.get("status")
        payment_status = checkout_session.get("payment_status")

        if payment_status == "paid":
            cls._mark_paid(
                reservation,
                session_id=session_id,
                payment_intent_id=checkout_session.get("payment_intent"),
            )
            return "paid"

        if session_status == cls.CHECKOUT_EXPIRED_STATUS:
            return cls._abandon(reservation, club)

        if reservation.stripe_checkout_session_id != session_id:
            reservation.stripe_checkout_session_id = session_id
            reservation.save(update_fields=["stripe_checkout_session_id"])

        return "waiting"


_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _optional_money(value, label):
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}は数字で入力してください。")
    if number < 0:
        raise ValueError(f"{label}は0以上にしてください。")
    from .charge_amounts import invalid_set_price

    message = invalid_set_price(number, allow_free=True)
    if message:
        raise ValueError(message)
    return number


def _optional_cap(value):
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("定員は数字で入力してください。")
    if number < 1:
        raise ValueError("定員は1以上にするか、空欄で無制限にしてください。")
    return number


def _flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _color(value, default):
    if value is None or value == "":
        return default
    text = str(value).strip()
    if not _HEX_COLOR.fullmatch(text):
        raise ValueError("色は #FFFFFF の形式で指定してください。")
    return text


def _parse_when(value, label):
    if not value:
        raise ValueError(f"{label}を入力してください。")

    parsed = parse_datetime(str(value))
    if parsed is None:
        try:
            parsed = datetime.strptime(str(value), "%Y-%m-%dT%H:%M")
        except ValueError:
            raise ValueError(f"{label}の形式が正しくありません。")

    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(
            parsed,
            timezone.get_current_timezone(),
        )
    return parsed


def _parse_starts_at(value):
    return _parse_when(value, "開催日時")


def _scheduled_freeze(*, payload, open_until, existing_frozen_at):
    raw = payload.get("frozen_at")
    if raw is None or str(raw).strip() == "":
        submitted = None
    else:
        submitted = _parse_when(raw, "凍結日時")

    now = timezone.now()
    if existing_frozen_at is not None and existing_frozen_at <= now:
        if (
            submitted is None
            or abs((submitted - existing_frozen_at).total_seconds()) >= 60
        ):
            raise ValueError("凍結済みの時刻は変更できません。")
        freeze_at = existing_frozen_at
    else:
        freeze_at = submitted

    if freeze_at is None:
        return None
    if open_until is None:
        raise ValueError("予約締切を設定してから凍結を予約してください。")
    if freeze_at < open_until + timedelta(hours=1):
        raise ValueError("凍結は予約締切の1時間後以降に設定してください。")
    return freeze_at


def save_section_event(*, club, section_id, title, payload):
    if not isinstance(payload, dict):
        payload = {}

    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("タイトルを入力してください。")

    audience = payload.get("audience") or Event.Audience.BOTH
    if audience not in Event.Audience.values:
        raise ValueError("予約できる人の設定が正しくありません。")

    from .visitor_booking import (
        AUTH_GUEST,
        AUTH_LOGIN_REQUIRED,
        CONFIRM_EMAIL_LINK,
        CONFIRM_INSTANT,
        visitor_booking_auth,
        visitor_booking_confirm,
    )

    booking_confirm = str(payload.get("visitor_booking_confirm") or "").strip()
    if not booking_confirm:
        booking_confirm = visitor_booking_confirm(club)
    if booking_confirm not in (CONFIRM_EMAIL_LINK, CONFIRM_INSTANT):
        raise ValueError("予約の進め方の設定が正しくありません。")

    kind = payload.get("kind") or "standard"
    if kind not in {
        "standard",
        "test",
        "competition",
        "duel",
        "tournament",
        "team_battle",
        "team_tournament",
    }:
        raise ValueError("イベントの種類が正しくありません。")

    booking_auth = str(payload.get("visitor_booking_auth") or "").strip()
    if not booking_auth:
        creating = not Event.objects.filter(club=club, section_id=section_id).exists()
        booking_auth = (
            AUTH_LOGIN_REQUIRED
            if creating and kind != "standard"
            else visitor_booking_auth(club)
        )
    if booking_auth not in (AUTH_GUEST, AUTH_LOGIN_REQUIRED):
        raise ValueError("ログインの設定が正しくありません。")

    description = str(payload.get("description") or "").strip()
    if len(description) > 4000:
        raise ValueError("説明は4000文字以内にしてください。")

    terms = str(payload.get("terms") or "").strip()
    if len(terms) > 8000:
        raise ValueError("参加条件は8000文字以内にしてください。")

    picture = str(payload.get("picture") or "").strip()
    if len(picture) > 1000:
        raise ValueError("画像のURLが長すぎます。")

    addons = _event_addons(payload)
    prices = _event_prices(payload, audience, len(addons))
    timed = kind in {
        "test",
        "competition",
        "duel",
        "tournament",
        "team_battle",
        "team_tournament",
    }
    results_public = timed and _flag(payload.get("results_public"))
    if timed:
        open_until = _parse_when(payload.get("reservations_open_until"), "予約締切")
    elif payload.get("reservations_open_until"):
        open_until = _parse_when(payload.get("reservations_open_until"), "予約締切")
    else:
        open_until = None
    starts_at = _parse_starts_at(payload.get("starts_at"))
    existing_event = Event.objects.filter(club=club, section_id=section_id).first()
    now = timezone.now()
    same_start = (
        existing_event is not None
        and abs((existing_event.starts_at - starts_at).total_seconds()) < 60
    )
    if starts_at <= now and not same_start:
        raise ValueError("開催日時は今より後にしてください。")
    if open_until is not None and open_until >= starts_at:
        raise ValueError("予約締切は開催日時より前にしてください。")

    sheet_model = {
        "test": Test,
        "competition": Competition,
        "duel": Duel,
        "tournament": Tournament,
        "team_battle": TeamBattle,
        "team_tournament": TeamTournament,
    }.get(kind)
    existing_sheet = (
        sheet_model.objects.filter(event=existing_event).only("frozen_at").first()
        if sheet_model is not None and existing_event is not None
        else None
    )
    existing_frozen_at = (
        existing_sheet.frozen_at if existing_sheet is not None else None
    )
    if timed and "frozen_at" in payload:
        freeze_at = _scheduled_freeze(
            payload=payload,
            open_until=open_until,
            existing_frozen_at=existing_frozen_at,
        )
        if freeze_at is not None and freeze_at >= starts_at:
            raise ValueError("凍結は開催日時より前にしてください。")
    elif timed:
        freeze_at = existing_frozen_at
    else:
        freeze_at = None

    defaults = {
        "title": clean_title[:200],
        "description": description,
        "terms": terms,
        "picture": picture,
        "starts_at": starts_at,
        "reservations_open_until": None if timed else open_until,
        "reservation_limit": _optional_cap(payload.get("reservation_limit")),
        "audience": audience,
        "visitor_booking_confirm": booking_confirm,
        "visitor_booking_auth": booking_auth,
        "reservation_payment_options": (
            OPTION_CASH
            if not card_payments_ready(club)
            else clean_payment_option(
                payload.get("payment_options"),
                default=(
                    existing_event.reservation_payment_options
                    if existing_event is not None
                    else (
                        club.lesson_reservation_payment_options
                        or DEFAULT_PAYMENT_OPTION
                    )
                ),
            )
        ),
        "title_color": _color(payload.get("title_color"), "#1c1917"),
        "description_color": _color(payload.get("description_color"), "#57534e"),
        "detail_color": _color(payload.get("detail_color"), "#44403c"),
        "button_color": _color(payload.get("button_color"), "#1c1917"),
        "button_text_color": _color(payload.get("button_text_color"), "#faf6f1"),
        "live_section_id": section_id,
    }

    event, _created = Event.objects.update_or_create(
        club=club,
        section_id=section_id,
        defaults=defaults,
    )
    sheet_defaults = {
        "results_public": results_public,
        "reservations_open_until": open_until,
        "frozen_at": freeze_at,
    }
    if kind == "test":
        Test.objects.update_or_create(event=event, defaults=sheet_defaults)
    elif kind == "competition":
        Competition.objects.update_or_create(event=event, defaults=sheet_defaults)
    elif kind == "duel":
        Duel.objects.update_or_create(event=event, defaults=sheet_defaults)
    elif kind == "tournament":
        Tournament.objects.update_or_create(event=event, defaults=sheet_defaults)
    elif kind == "team_battle":
        TeamBattle.objects.update_or_create(event=event, defaults=sheet_defaults)
    elif kind == "team_tournament":
        TeamTournament.objects.update_or_create(event=event, defaults=sheet_defaults)
    if kind != "test":
        Test.objects.filter(event=event).delete()
    if kind != "competition":
        Competition.objects.filter(event=event).delete()
    if kind != "duel":
        Duel.objects.filter(event=event).delete()
    if kind != "tournament":
        Tournament.objects.filter(event=event).delete()
    if kind != "team_battle":
        TeamBattle.objects.filter(event=event).delete()
    if kind != "team_tournament":
        TeamTournament.objects.filter(event=event).delete()
    saved_links = [
        (
            price.name,
            list(price.divisions.values_list("id", flat=True)),
            list(price.brackets.values_list("id", flat=True)),
        )
        for price in event.prices.prefetch_related("divisions", "brackets")
    ]
    event.prices.all().delete()
    event.addons.all().delete()
    created_addons = [
        EventAddon.objects.create(
            event=event,
            name=item["name"],
            amount=item["amount"],
            position=item["position"],
        )
        for item in addons
    ]
    used = set()
    for item in prices:
        price = EventPrice.objects.create(
            event=event,
            name=item["name"],
            amount=item["amount"],
            for_members=item["for_members"],
            for_visitors=item["for_visitors"],
            position=item["position"],
        )
        for index, (name, division_ids, bracket_ids) in enumerate(saved_links):
            if index in used or name != price.name:
                continue
            used.add(index)
            if division_ids:
                price.divisions.set(Division.objects.filter(id__in=division_ids))
            if bracket_ids:
                price.brackets.set(Bracket.objects.filter(id__in=bracket_ids))
            break
        if item["addon_indexes"]:
            price.addons.set([created_addons[index] for index in item["addon_indexes"]])
    return event


def _price_flag(value, default=True):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _event_addons(payload):
    raw = payload.get("addons")
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("追加メニューの形式が正しくありません。")

    cleaned = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        amount_raw = item.get("amount")
        blank_amount = amount_raw is None or amount_raw == ""
        if not name and blank_amount:
            continue
        if not name:
            raise ValueError("追加メニューの名前を入力してください。")
        if len(name) > 80:
            raise ValueError("追加メニューの名前は80文字以内にしてください。")
        amount = _optional_money(amount_raw, "追加メニュー")
        cleaned.append({
            "name": name,
            "amount": 0 if amount is None else amount,
            "position": len(cleaned),
        })

    if len(cleaned) > 20:
        raise ValueError("追加メニューは20件までです。")
    return cleaned


def _addon_indexes(value, addon_count):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("追加メニューの付け方が正しくありません。")
    indexes = []
    seen = set()
    for raw in value:
        try:
            index = int(raw)
        except (TypeError, ValueError):
            raise ValueError("追加メニューの付け方が正しくありません。")
        if index < 0 or index >= addon_count:
            raise ValueError("追加メニューの付け方が正しくありません。")
        if index in seen:
            continue
        seen.add(index)
        indexes.append(index)
    return indexes


def _event_prices(payload, audience, addon_count=0):
    raw = payload.get("prices")
    if not isinstance(raw, list):
        raise ValueError("料金を1つ以上追加してください。")

    cleaned = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        amount_raw = item.get("amount")
        blank_amount = amount_raw is None or amount_raw == ""
        if not name and blank_amount:
            continue
        if not name:
            raise ValueError("料金の名前を入力してください。")
        if len(name) > 80:
            raise ValueError("料金の名前は80文字以内にしてください。")
        amount = _optional_money(amount_raw, "料金")
        if audience == Event.Audience.MEMBERS:
            for_members, for_visitors = True, False
        elif audience == Event.Audience.VISITORS:
            for_members, for_visitors = False, True
        else:
            for_members = _price_flag(item.get("for_members"), True)
            for_visitors = _price_flag(item.get("for_visitors"), True)
            if not for_members and not for_visitors:
                raise ValueError("料金ごとに会員か一般を選んでください。")
        cleaned.append({
            "name": name,
            "amount": 0 if amount is None else amount,
            "for_members": for_members,
            "for_visitors": for_visitors,
            "position": len(cleaned),
            "addon_indexes": _addon_indexes(item.get("addon_indexes"), addon_count),
        })

    if not cleaned:
        raise ValueError("料金を1つ以上追加してください。")
    if len(cleaned) > 20:
        raise ValueError("料金は20件までです。")
    if audience in (Event.Audience.MEMBERS, Event.Audience.BOTH) and not any(
        item["for_members"] for item in cleaned
    ):
        raise ValueError("会員が選べる料金を1つ以上追加してください。")
    if audience in (Event.Audience.VISITORS, Event.Audience.BOTH) and not any(
        item["for_visitors"] for item in cleaned
    ):
        raise ValueError("一般が選べる料金を1つ以上追加してください。")
    return cleaned


ARCHIVE_VISIBILITIES = {"owner", "members", "public"}
ARCHIVE_TITLES = {
    "event": "過去のイベント",
    "competition": "過去の試合",
    "test": "過去の試験",
}


def _event_bucket(event):
    event_id = event.id
    if Test.objects.filter(event_id=event_id).exists():
        return "test"
    if (
        Competition.objects.filter(event_id=event_id).exists()
        or Duel.objects.filter(event_id=event_id).exists()
        or Tournament.objects.filter(event_id=event_id).exists()
        or TeamBattle.objects.filter(event_id=event_id).exists()
        or TeamTournament.objects.filter(event_id=event_id).exists()
    ):
        return "competition"
    return "event"


def _archive_slug(value):
    text = unicodedata.normalize("NFKC", str(value or "").strip())
    text = re.sub(r"[^\w\s\-ぁ-んァ-ン一-龯]", "", text)
    text = re.sub(r"[\s\-]+", "-", text).strip("-").lower()
    return text or "section"


def _ensure_archive_section(club, bucket):
    raw = club.page_content
    try:
        if not raw:
            page = {
                "version": 1,
                "next_section_id": 1,
                "sections": {},
            }
        elif isinstance(raw, dict):
            page = raw
        else:
            page = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("ページの内容を読み取れません。") from exc
    sections = page.setdefault("sections", {})
    for section in sections.values():
        if section.get("type") == "past" and section.get("bucket") == bucket:
            return section["id"]

    title = ARCHIVE_TITLES[bucket]
    highest = max(
        [int(section.get("id") or 0) for section in sections.values()] or [0]
    )
    section_id = max(int(page.get("next_section_id") or 1), highest + 1)
    orders = [int(section.get("order") or 0) for section in sections.values()]
    order = (max(orders) if orders else 0) + 1
    used = set()
    for section in sections.values():
        if section.get("slug"):
            used.add(section["slug"])
        used.update(section.get("previous_slugs") or [])
    slug = _archive_slug(title)
    base = slug
    suffix = 2
    while slug in used:
        slug = f"{base}-{suffix}"
        suffix += 1
    sections[str(section_id)] = {
        "id": section_id,
        "order": order,
        "title": title,
        "type": "past",
        "bucket": bucket,
        "slug": slug,
    }
    page["next_section_id"] = section_id + 1
    _save_page(club, page)
    return section_id


def _load_page(club):
    raw = club.page_content
    if not raw:
        return {
            "version": 1,
            "next_section_id": 1,
            "sections": {},
        }
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


def _save_page(club, page):
    club.page_content = json.dumps(page)
    club.save(update_fields=["page_content"])


def _drop_empty_event_section(club, section_id, *, ignore_ids=()):
    remaining = Event.objects.filter(
        club=club,
        section_id=section_id,
        archive_visibility__isnull=True,
    )
    if ignore_ids:
        remaining = remaining.exclude(id__in=ignore_ids)
    if remaining.exists():
        return
    try:
        page = _load_page(club)
    except json.JSONDecodeError:
        return
    sections = page.setdefault("sections", {})
    removed = None
    removed_key = None
    for key, section in sections.items():
        if (
            int(section.get("id") or 0) == int(section_id)
            and section.get("type") == "event"
        ):
            removed = section
            removed_key = key
            break
    if removed is None or removed_key is None:
        return
    removed_order = int(removed.get("order") or 0)
    sections.pop(removed_key)
    for section in sections.values():
        if int(section.get("order") or 0) > removed_order:
            section["order"] -= 1
    _save_page(club, page)


def _open_event_reservations(event):
    return EventReservation.objects.filter(
        event=event,
        is_deleted=False,
        canceled=False,
    )


def _clean_cancel_reason(reason):
    text = str(reason or "").strip()
    if not text:
        raise ValueError("中止の理由を入力してください。")
    if len(text) > 500:
        raise ValueError("中止の理由は500文字以内にしてください。")
    return text


def _future_visible_until(value):
    until = _parse_when(value, "表示期限")
    if until <= timezone.now():
        raise ValueError("表示期限は今より後にしてください。")
    return until


def set_event_reservations_paused(*, club, event_id, paused):
    event = Event.objects.filter(id=event_id, club=club).first()
    if event is None:
        raise ValueError("イベントが見つかりません。")
    if event.canceled_at or event.archive_visibility:
        raise ValueError("このイベントの予約受付は変更できません。")
    event.reservations_paused = bool(paused)
    event.save(update_fields=["reservations_paused"])
    return event


def cancel_section_event(*, club, event_id, reason, visible_until):
    with transaction.atomic():
        event = (
            Event.objects
            .select_for_update()
            .filter(id=event_id, club=club)
            .first()
        )
        if event is None:
            raise ValueError("イベントが見つかりません。")
        if event.archive_visibility:
            raise ValueError("終了したイベントは中止できません。")
        if event.canceled_at:
            raise ValueError("このイベントはすでに中止しています。")
        if _open_event_reservations(event).exists():
            raise ValueError(
                "未キャンセルの予約が残っています。"
                "予約をすべてキャンセルしてから中止してください。"
            )
        event.cancel_reason = _clean_cancel_reason(reason)
        event.cancel_visible_until = _future_visible_until(visible_until)
        event.canceled_at = timezone.now()
        event.reservations_paused = True
        event.save(update_fields=[
            "cancel_reason",
            "cancel_visible_until",
            "canceled_at",
            "reservations_paused",
        ])
        from .models import MemberRecord
        MemberRecord.objects.filter(event=event).delete()
    return event


def update_event_cancellation(*, club, event_id, reason, visible_until):
    with transaction.atomic():
        event = (
            Event.objects
            .select_for_update()
            .filter(id=event_id, club=club)
            .first()
        )
        if event is None:
            raise ValueError("イベントが見つかりません。")
        if not event.canceled_at or event.cancel_visible_until is None:
            raise ValueError("中止したイベントだけ変更できます。")
        if event.cancel_visible_until <= timezone.now():
            raise ValueError("表示期限を過ぎたため、このイベントは変更できません。")
        event.cancel_reason = _clean_cancel_reason(reason)
        event.cancel_visible_until = _future_visible_until(visible_until)
        event.save(update_fields=["cancel_reason", "cancel_visible_until"])
    return event


def expire_canceled_events(club):
    now = timezone.now()
    expired = list(
        Event.objects.filter(
            club=club,
            canceled_at__isnull=False,
            cancel_visible_until__lte=now,
        )
    )
    if not expired:
        return
    ids = [event.id for event in expired]
    Event.objects.filter(id__in=ids, live_section_id__isnull=False).update(
        live_section_id=None
    )
    for section_id in {event.section_id for event in expired}:
        _drop_empty_event_section(club, section_id, ignore_ids=ids)


def dismiss_open_event_reservation(*, reservation_id, user):
    with transaction.atomic():
        reservation = (
            EventReservation.objects
            .select_for_update()
            .select_related("club", "event")
            .filter(id=reservation_id, is_deleted=False)
            .first()
        )
        if reservation is None:
            raise ValueError("予約が見つかりません。")
        if reservation.club.owner_id != getattr(user, "id", None):
            raise PermissionError("この予約をキャンセルする権限がありません。")
        if reservation.canceled:
            return reservation
        from .reservation_cancel import placement_cancel_message

        placed = placement_cancel_message(reservation, owner=True)
        if placed:
            raise ValueError(placed)
        if reservation.status == EventReservation.Status.PAID:
            raise ValueError("支払い済みの予約は、返金してからキャンセルしてください。")
        if reservation.stripe_payment_intent_id or reservation.paid_at:
            raise ValueError("支払いが完了しているため、返金してください。")
        club = reservation.club
        session_id = reservation.stripe_checkout_session_id
        reservation.canceled = True
        reservation.save(update_fields=["canceled"])

    if session_id and club.stripe_account_id:
        try:
            stripe.checkout.Session.expire(
                session_id,
                stripe_account=club.stripe_account_id,
            )
        except Exception:
            logger.exception("Failed to expire event checkout session %s", session_id)
    return reservation


def finish_section_event(*, club, event_id, visibility):
    if visibility not in ARCHIVE_VISIBILITIES:
        raise ValueError("公開範囲を選んでください。")
    with transaction.atomic():
        locked = Club.objects.select_for_update().get(pk=club.pk)
        event = (
            Event.objects
            .select_for_update()
            .filter(id=event_id, club=locked)
            .first()
        )
        if event is None:
            raise ValueError("イベントが見つかりません。")
        if event.archive_visibility:
            raise ValueError("このイベントはすでに終了しています。")
        if event.canceled_at:
            raise ValueError("中止したイベントは終了できません。")
        if event.starts_at > timezone.now():
            raise ValueError("開催日時を過ぎてから終了できます。")
        unsettled = EventReservation.objects.filter(
            event=event,
            is_deleted=False,
            canceled=False,
            refunded_at__isnull=True,
        ).exclude(status=EventReservation.Status.PAID)
        if unsettled.exists():
            raise ValueError(
                "支払い済み、キャンセル済み、または返金済みでない予約が残っています。"
                "それらを処理してから終了してください。"
            )
        previous_section_id = event.section_id
        event.section_id = _ensure_archive_section(locked, _event_bucket(event))
        event.live_section_id = None
        event.archive_visibility = visibility
        event.save(update_fields=["section_id", "live_section_id", "archive_visibility"])
        _drop_empty_event_section(locked, previous_section_id)
    return event


def set_event_archive_visibility(*, club, event_id, visibility):
    if visibility not in ARCHIVE_VISIBILITIES:
        raise ValueError("公開範囲を選んでください。")
    event = Event.objects.filter(id=event_id, club=club).first()
    if event is None:
        raise ValueError("イベントが見つかりません。")
    if not event.archive_visibility:
        raise ValueError("終了したイベントだけ公開範囲を変更できます。")
    event.archive_visibility = visibility
    event.save(update_fields=["archive_visibility"])
    return event
