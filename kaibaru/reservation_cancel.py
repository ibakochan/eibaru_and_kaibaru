from django.core.signing import BadSignature, Signer
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (
    BattleMember,
    BracketEntry,
    DivisionEntry,
    EventReservation,
    Pairing,
    Reservation,
    ServiceReservation,
    TournamentTeamMember,
)


OWNER_PLACEMENT_MESSAGE = (
    "この人はすでに大会の組み合わせに入っています。"
    "先にチーム、ブラケット、種目、または対戦から外してください。"
)
PARTICIPANT_PLACEMENT_MESSAGE = (
    "すでに大会の組み合わせに入っています。"
    "キャンセルするには、大会の担当者に連絡してください。"
)


_signer = Signer(salt="kaibaru-reservation-cancel")


def make_cancel_token(kind, reservation_id):
    return _signer.sign(f"{kind}:{reservation_id}")


def cancel_url(club, kind, reservation_id):
    token = make_cancel_token(kind, reservation_id)
    return (
        f"https://{club.subdomain}.kaibaru.jp/"
        f"cancel_reservation/{token}/"
    )


def restore_url(club, kind, reservation_id):
    token = make_cancel_token(kind, reservation_id)
    return (
        f"https://{club.subdomain}.kaibaru.jp/"
        f"restore_reservation/{token}/"
    )


def owner_may_cancel_free(reservation, user):
    """Owner cancel for a confirmed reservation that took no money and no ticket."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if reservation.club.owner_id != user.id:
        return False
    if reservation.canceled or getattr(reservation, "refunded_at", None):
        return False
    if reservation.status != "paid":
        return False
    if reservation.amount != 0:
        return False
    if (reservation.payment_method or "") == "ticket":
        return False
    return True


def is_card_charge(reservation):
    """A card payment. Free checkouts stored as stripe are not card charges."""
    method = (getattr(reservation, "payment_method", None) or "").strip()
    try:
        amount = int(getattr(reservation, "amount", 0) or 0)
    except (TypeError, ValueError):
        amount = 0
    return method == "stripe" and amount > 0


def is_ticket_booking(reservation):
    method = (getattr(reservation, "payment_method", None) or "").strip()
    return method == "ticket"


REFUND_IN_PROGRESS_CANCEL = "返金の処理中のため、キャンセルできません。"
REFUND_IN_PROGRESS_UNDO = "返金の処理中のため、キャンセルを取り消せません。"
KEY_TAKEN = "この日時はすでに別の予約で埋まっています。"
CANCEL_ALREADY_FINISHED = "この予約はすでに終了しているため、キャンセルできません。"
EVENT_STARTED_SELF_CANCEL = (
    "イベントの開催後は、自分ではキャンセルできません。"
    "クラブのオーナーに連絡してください。"
)


def refund_in_progress(reservation):
    return bool(getattr(reservation, "refund_started_at", None)) and not getattr(
        reservation, "refunded_at", None
    )


def release_card_reservation_key(reservation):
    """Move a refunded card or ticket booking off the open key so a new row can use it.

    A cancellation the booker makes, with no refund, keeps the key so the
    same row can be undone. The refunded row keeps its id, payment, and refund,
    and is not reused.
    """
    if reservation is None or not getattr(reservation, "pk", None):
        return False
    if not is_card_charge(reservation) and not is_ticket_booking(reservation):
        return False
    key = reservation.reservation_key or ""
    suffix = f":closed:{reservation.id}"
    if key.endswith(suffix):
        return False
    reservation.reservation_key = f"{key}{suffix}"[:255]
    return True


def restore_open_reservation_key(reservation):
    """Put a self-canceled card back on its open key if a refund had moved it."""
    if reservation is None or not getattr(reservation, "pk", None):
        return False
    key = reservation.reservation_key or ""
    suffix = f":closed:{reservation.id}"
    if not key.endswith(suffix):
        return False
    reservation.reservation_key = key[: -len(suffix)]
    return True


def _save_key_change(reservation, fields):
    try:
        with transaction.atomic():
            reservation.save(update_fields=fields)
    except IntegrityError:
        raise ValueError(KEY_TAKEN) from None


def lock_reservation_for_booking(model, reservation_key):
    """The open booking, or a card or ticket the booker canceled that still belongs to this key.

    A refund moves the key aside, so a refunded row is not returned and a new
    booking can be created. A self-cancel keeps the key. Rows already moved
    aside before that change are still found here, so booking again undoes
    the cancellation instead of charging again or spending another ticket.
    """
    existing = (
        model.objects.select_for_update()
        .filter(reservation_key=reservation_key)
        .first()
    )
    if existing is not None:
        return existing
    prefix = f"{reservation_key}:closed:"
    rows = list(
        model.objects.select_for_update().filter(
            reservation_key__startswith=prefix,
            canceled=True,
            refunded_at__isnull=True,
        )
    )
    matched = [
        row
        for row in rows
        if (row.reservation_key or "") == f"{reservation_key}:closed:{row.id}"
    ]
    if any(refund_in_progress(row) for row in matched):
        raise ValueError(REFUND_IN_PROGRESS_UNDO)
    paid = [
        row
        for row in matched
        if (is_card_charge(row) or is_ticket_booking(row))
        and (getattr(row, "status", None) or "") == "paid"
    ]
    if len(paid) == 1:
        return paid[0]
    return None


def settle_canceled_card(existing):
    """What to do when a booking finds a canceled card or ticket row on the open key.

    A refunded row gives up the key and is left as history. The caller creates
    a new booking. A row the booker canceled, with no refund, is turned back
    on. That does not start a new charge or spend another ticket.
    """
    if existing is None or not existing.canceled:
        return existing
    if not is_card_charge(existing) and not is_ticket_booking(existing):
        return existing
    if getattr(existing, "refunded_at", None):
        if release_card_reservation_key(existing):
            existing.save(update_fields=["reservation_key"])
        return None
    if (getattr(existing, "status", None) or "") != "paid":
        return existing
    if refund_in_progress(existing):
        raise ValueError(REFUND_IN_PROGRESS_UNDO)
    reason = restore_block_reason(existing)
    if reason:
        raise ValueError(reason)
    fields = ["canceled"]
    if restore_open_reservation_key(existing):
        fields.append("reservation_key")
    existing.canceled = False
    existing._reopened = True
    _save_key_change(existing, fields)
    return existing


def reopened_paid_card(rows):
    return bool(rows) and all(
        is_card_charge(row)
        and not row.canceled
        and (getattr(row, "status", None) or "") == "paid"
        for row in rows
    )


def reservation_kind(reservation):
    if isinstance(reservation, Reservation):
        return "lesson"
    if isinstance(reservation, EventReservation):
        return "event"
    if isinstance(reservation, ServiceReservation):
        return "service"
    return None


def _restore_closed_kind(reservation):
    """A refunded booking stays canceled. A card or ticket the booker canceled can be undone."""
    if getattr(reservation, "refunded_at", None):
        return True
    if refund_in_progress(reservation):
        return True
    return False


def owner_may_restore_free(reservation, user):
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if reservation.club.owner_id != user.id:
        return False
    if not reservation.canceled or getattr(reservation, "refunded_at", None):
        return False
    if reservation.amount != 0:
        return False
    if _restore_closed_kind(reservation):
        return False
    return True


def participant_restore_allowed_for_method(reservation):
    """Cash, free, and unrefunded card or ticket bookings may be undone. A refund stays canceled."""
    if getattr(reservation, "refunded_at", None):
        return False
    return not _restore_closed_kind(reservation)


def restore_block_reason(reservation):
    """Why this cancellation cannot be undone, or None when it can."""
    kind = reservation_kind(reservation)
    if kind is None:
        return "この予約はキャンセルを取り消せません。"
    if cancel_is_closed(kind, reservation):
        return "この予約はすでに終了しているため、キャンセルを取り消せません。"

    try:
        if kind == "lesson":
            from .rules_reservations import assert_lesson_has_spots, hold_cutoff_at

            assert_lesson_has_spots(
                lesson=reservation.lesson,
                reservation_date=reservation.reservation_date,
                hold_cutoff=hold_cutoff_at(),
                needed=1,
                exclude_ids=[reservation.id],
            )
        elif kind == "service":
            from .service_worker_schedule import pick_worker

            preferred = reservation.preferred_worker_id or reservation.worker_id
            worker = pick_worker(
                reservation.club,
                reservation.course,
                reservation.reservation_date,
                reservation.start_time,
                reservation.end_time,
                exclude_reservation_id=reservation.id,
                preferred_worker=preferred,
            )
            if worker is None:
                raise ValueError("この時間に空いているワーカーがいません。")
        else:
            from .service_event import assert_event_has_spots, hold_cutoff_at

            assert_event_has_spots(
                event=reservation.event,
                hold_cutoff=hold_cutoff_at(),
                needed=1,
                exclude_ids=[reservation.id],
            )
    except ValueError as exc:
        return str(exc) or "定員に達しているため、キャンセルを取り消せません。"

    return None


def participant_may_restore(reservation):
    """Customers may undo a cancellation while the date is still open and a spot remains."""
    if not reservation.canceled:
        return False
    if not participant_restore_allowed_for_method(reservation):
        return False
    return restore_block_reason(reservation) is None


def read_cancel_token(token):
    try:
        raw = _signer.unsign(token)
    except BadSignature:
        return None

    kind, separator, reservation_id = raw.partition(":")
    if separator != ":" or kind not in {"lesson", "event", "service"}:
        return None

    try:
        reservation_id = int(reservation_id)
    except ValueError:
        return None

    if kind == "lesson":
        reservation = (
            Reservation.objects
            .select_related("club", "lesson")
            .filter(id=reservation_id)
            .first()
        )
    elif kind == "event":
        reservation = (
            EventReservation.objects
            .select_related("club", "event")
            .filter(id=reservation_id)
            .first()
        )
    else:
        reservation = (
            ServiceReservation.objects
            .select_related("club", "course", "worker")
            .filter(id=reservation_id)
            .first()
        )

    if reservation is None:
        return {"kind": kind, "reservation": None}

    return {"kind": kind, "reservation": reservation}


def placed_event_reservation_ids(reservation_ids):
    ids = [item for item in reservation_ids if item]
    if not ids:
        return set()
    placed = set(
        BracketEntry.objects.filter(reservation_id__in=ids).values_list(
            "reservation_id",
            flat=True,
        )
    )
    placed.update(
        DivisionEntry.objects.filter(reservation_id__in=ids).values_list(
            "reservation_id",
            flat=True,
        )
    )
    placed.update(
        Pairing.objects.filter(first_id__in=ids).values_list("first_id", flat=True)
    )
    placed.update(
        Pairing.objects.filter(second_id__in=ids).values_list("second_id", flat=True)
    )
    placed.update(
        TournamentTeamMember.objects.filter(reservation_id__in=ids).values_list(
            "reservation_id",
            flat=True,
        )
    )
    placed.update(
        BattleMember.objects.filter(reservation_id__in=ids).values_list(
            "reservation_id",
            flat=True,
        )
    )
    return placed


def placement_cancel_message(reservation, *, owner):
    if reservation.id not in placed_event_reservation_ids([reservation.id]):
        return None
    if owner:
        return OWNER_PLACEMENT_MESSAGE
    return PARTICIPANT_PLACEMENT_MESSAGE


def cancel_is_closed(kind, reservation):
    now = timezone.now()
    if kind == "lesson":
        return reservation.reservation_date < timezone.localdate()
    if kind == "service":
        today = timezone.localdate()
        if reservation.reservation_date < today:
            return True
        if reservation.reservation_date > today:
            return False
        return reservation.start_time <= timezone.localtime().time()
    return reservation.event.starts_at <= now


def club_owner_request(request, reservation):
    user = getattr(request, "user", None)
    return (
        user is not None
        and getattr(user, "is_authenticated", False)
        and reservation.club.owner_id == user.id
    )


def cancel_closed_message(request, kind, reservation):
    """Why this cancel is closed, or None when the requester may still cancel."""
    if not cancel_is_closed(kind, reservation):
        return None
    if kind == "event" and club_owner_request(request, reservation):
        return None
    if kind == "event":
        return EVENT_STARTED_SELF_CANCEL
    return CANCEL_ALREADY_FINISHED
