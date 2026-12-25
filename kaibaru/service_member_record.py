import random

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import (
    Competition,
    Duel,
    EventReservation,
    MemberRecord,
    Pairing,
    Placement,
    Test,
    TestResult,
)
from .service_event_read import reservation_addons_payload, reservation_base_amount


def event_test(event):
    try:
        return event.test
    except Test.DoesNotExist:
        return None


def test_payload(test):
    return {
        "id": test.id,
        "results_public": test.results_public,
        "reservations_open_until": test.reservations_open_until,
        "frozen_at": test.frozen_at,
    }


def event_competition(event):
    try:
        return event.competition
    except Competition.DoesNotExist:
        return None


def _paid_rows(event):
    return EventReservation.objects.filter(
        event=event,
        is_deleted=False,
        canceled=False,
        status=EventReservation.Status.PAID,
    )


def _visible_paid_rows(event, public, user):
    from .service_event_read import owned_member_ids, paid_reservations

    user_id = user.id if user is not None and getattr(user, "is_authenticated", False) else None
    key = (bool(public), user_id)
    cache = getattr(event, "_visible_paid_cache", None)
    if cache is None:
        cache = {}
        event._visible_paid_cache = cache
    if key in cache:
        return cache[key]

    rows = paid_reservations(event)
    if public or (user_id is not None and event.club.owner_id == user.id):
        visible = rows
    elif user_id is None:
        visible = []
    else:
        owned = owned_member_ids(event.club, user)
        email = (getattr(user, "email", "") or "").strip().lower()
        visible = [
            row
            for row in rows
            if row.member_id in owned
            or row.user_id == user.id
            or (email and (row.email or "").strip().lower() == email)
        ]
    cache[key] = visible
    return visible


def visible_test_results(event, user):
    test = event_test(event)
    if test is None:
        return None

    rows = _visible_paid_rows(event, test.results_public, user)
    saved = {
        item.reservation_id: item
        for item in TestResult.objects.filter(test=test, reservation__in=rows)
    }
    return [
        {
            "id": row.id,
            "full_name": row.full_name,
            "result": saved[row.id].score if row.id in saved else "",
            "description": saved[row.id].description if row.id in saved else "",
            "details": saved[row.id].details if row.id in saved else [],
            "place": None,
            "price_name": row.price_name,
            "amount": row.amount,
            "member": row.member_id,
            **_person(row),
        }
        for row in rows
    ]


def visible_competition_results(event, user):
    competition = event_competition(event)
    if competition is None:
        return None

    from .service_event_read import paid_reservations

    rows = _visible_paid_rows(event, competition.results_public, user)
    places = dict(
        Placement.objects.filter(
            competition=competition,
            reservation__in=rows,
        ).values_list("reservation_id", "place")
    )
    total = len(paid_reservations(event))
    placed = []
    unplaced = []
    for row in rows:
        place = places.get(row.id)
        item = {
            "id": row.id,
            "full_name": row.full_name,
            "result": f"{place}位 / {total}人" if place else "",
            "place": place,
            "price_name": row.price_name,
            "amount": row.amount,
            "member": row.member_id,
            **_person(row),
        }
        if place:
            placed.append(item)
        else:
            unplaced.append(item)
    placed.sort(key=lambda item: (item["place"], item["full_name"]))
    return placed + unplaced


def purchased_price(reservation):
    from .models import EventPrice

    name = (reservation.price_name or "").strip()
    if not name:
        return None
    return (
        EventPrice.objects.filter(event_id=reservation.event_id, name=name)
        .order_by("position", "id")
        .first()
    )


def _record_user(reservation):
    if reservation.user_id:
        return reservation.user
    member = reservation.member
    if member is None:
        return None
    return member.owner or member.user


def repair_member_booking_records():
    """Keep event records on the member who made the booking."""
    mismatched = MemberRecord.objects.filter(
        reservation__member_id__isnull=False,
    ).exclude(member_id=F("reservation__member_id"))
    for record in mismatched.select_related("reservation"):
        record.member_id = record.reservation.member_id
        record.save(update_fields=["member", "updated_at"])


def keep_record_users_for_member(member):
    """Stamp the account on this member's records before the member is removed."""
    user = member.owner or member.user
    if user is None:
        return
    MemberRecord.objects.filter(member=member, user__isnull=True).update(user=user)


def _sync_member_record(
    reservation,
    score,
    kind=MemberRecord.Kind.TEST,
    details=None,
    division=None,
    bracket=None,
    record_name=None,
    description=None,
):
    account = _record_user(reservation)
    if not reservation.member_id and account is None:
        return

    occurred_on = timezone.localtime(reservation.event.starts_at).date()
    records = MemberRecord.objects.filter(reservation=reservation)
    if division is not None:
        records = records.filter(division=division)
    elif bracket is not None:
        records = records.filter(bracket=bracket)
    else:
        records = records.filter(division__isnull=True, bracket__isnull=True)
    record = records.order_by("id").first()
    name = (record_name or reservation.event.title or "")[:200] or "記録"
    if record is None:
        MemberRecord.objects.create(
            club=reservation.club,
            member=reservation.member,
            user=account,
            event=reservation.event,
            reservation=reservation,
            division=division,
            bracket=bracket,
            kind=kind,
            name=name,
            occurred_on=occurred_on,
            result=score,
            description=description if description is not None else "",
            details=details if details is not None else [],
        )
        return

    update_fields = ["event", "kind", "result", "updated_at"]
    if reservation.member_id and record.member_id != reservation.member_id:
        record.member = reservation.member
        update_fields.append("member")
    if record.user_id is None and account is not None:
        record.user = account
        update_fields.append("user")
    record.event = reservation.event
    record.kind = kind
    record.result = score
    if record_name:
        record.name = name
        update_fields.append("name")
    if division is not None and record.division_id != division.id:
        record.division = division
        update_fields.append("division")
    if bracket is not None and record.bracket_id != bracket.id:
        record.bracket = bracket
        update_fields.append("bracket")
    if details is not None:
        record.details = details
        update_fields.append("details")
    if description is not None:
        record.description = description
        update_fields.append("description")
    record.save(update_fields=update_fields)


def _clean_result_details(value):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("詳細は項目の一覧で入力してください。")
    cleaned = []
    for item in value:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        detail_value = str(item.get("value") or "").strip()
        if not label and not detail_value:
            continue
        if not label:
            raise ValueError("項目名を入力してください。")
        if len(label) > 40:
            raise ValueError("項目名は40文字以内にしてください。")
        if len(detail_value) > 200:
            raise ValueError("項目の内容は200文字以内にしてください。")
        cleaned.append({"label": label, "value": detail_value})
    if len(cleaned) > 30:
        raise ValueError("項目は30件までです。")
    return cleaned


@transaction.atomic
def set_test_result(reservation, result_text, description=None, details=None):
    test = event_test(reservation.event)
    if test is None:
        raise ValueError("テストの結果だけ入力できます。")

    text = str(result_text or "").strip()
    if len(text) > 80:
        raise ValueError("結果は80文字以内にしてください。")
    note = str(description or "").strip()
    if len(note) > 4000:
        raise ValueError("説明は4000文字以内にしてください。")
    cleaned_details = _clean_result_details(details)

    TestResult.objects.update_or_create(
        reservation=reservation,
        defaults={
            "test": test,
            "score": text,
            "description": note,
            "details": cleaned_details,
        },
    )
    _sync_member_record(
        reservation,
        text,
        MemberRecord.Kind.TEST,
        cleaned_details,
        description=note,
    )
    return {
        "result": text,
        "description": note,
        "details": cleaned_details,
    }


@transaction.atomic
def clear_test_result(reservation):
    test = event_test(reservation.event)
    if test is None:
        raise ValueError("テストの結果だけ入力できます。")

    TestResult.objects.filter(reservation=reservation, test=test).delete()
    MemberRecord.objects.filter(
        reservation=reservation,
        kind=MemberRecord.Kind.TEST,
        division__isnull=True,
        bracket__isnull=True,
    ).delete()
    return {
        "result": "",
        "description": "",
        "details": [],
    }


def sync_test_result_from_record(record):
    if not record.reservation_id:
        return
    reservation = record.reservation
    test = event_test(reservation.event)
    if test is None:
        return
    TestResult.objects.update_or_create(
        reservation=reservation,
        defaults={
            "test": test,
            "score": record.result,
            "description": record.description or "",
            "details": record.details or [],
        },
    )


@transaction.atomic
def set_competition_place(reservation, place_value):
    competition = event_competition(reservation.event)
    if competition is None:
        raise ValueError("競技の順位だけ入力できます。")

    raw = str(place_value if place_value is not None else "").strip()
    if raw == "":
        Placement.objects.filter(reservation=reservation).delete()
        _sync_member_record(reservation, "", MemberRecord.Kind.INDIVIDUAL_COMPETITION)
        return None, ""

    try:
        place = int(raw)
    except (TypeError, ValueError):
        raise ValueError("順位は数字で入力してください。")
    if place < 1:
        raise ValueError("順位は1以上にしてください。")

    total = _paid_rows(reservation.event).count()
    if total < 1 or place > total:
        raise ValueError(f"順位は1から{total}までです。")
    if Placement.objects.filter(competition=competition, place=place).exclude(
        reservation=reservation
    ).exists():
        raise ValueError("その順位はすでに使われています。")

    Placement.objects.update_or_create(
        reservation=reservation,
        defaults={"competition": competition, "place": place},
    )
    label = f"{place}位 / {total}人"
    _sync_member_record(
        reservation,
        label,
        MemberRecord.Kind.INDIVIDUAL_COMPETITION,
    )
    return place, label


def sync_competition_place_from_record(record):
    if not record.reservation_id:
        return
    reservation = record.reservation
    if event_competition(reservation.event) is None:
        return
    if record.division_id:
        from .service_competition import set_division_place

        set_division_place(
            record.division.competition,
            record.division_id,
            record.reservation_id,
            record.result,
        )
        return
    text = (record.result or "").strip()
    if not text:
        set_competition_place(reservation, "")
        return
    digits = ""
    for char in text:
        if char.isdigit():
            digits += char
        elif digits:
            break
    if not digits:
        raise ValueError("順位は数字で入力してください。")
    set_competition_place(reservation, digits)


def event_duel(event):
    try:
        return event.duel
    except Duel.DoesNotExist:
        return None


def _person(reservation):
    from .reservation_person import reservation_person_fields

    return {
        "id": reservation.id,
        "full_name": reservation.full_name,
        "member": reservation.member_id,
        "price_name": reservation.price_name,
        "amount": reservation_base_amount(reservation),
        "addons": reservation_addons_payload(reservation),
        **reservation_person_fields(reservation),
    }


def _match_payload(pairing):
    return {
        "id": pairing.id,
        "position": pairing.position,
        "first": _person(pairing.first),
        "second": _person(pairing.second),
        "winner_id": pairing.winner_id,
        "drawn": pairing.drawn,
        "note": pairing.note,
    }


def _is_owner(event, user):
    return (
        user is not None
        and getattr(user, "is_authenticated", False)
        and event.club.owner_id == user.id
    )


def _duel_pairings(duel):
    cached = getattr(duel, "_pairing_rows", None)
    if cached is not None:
        return cached
    from .service_event_read import load_related

    cached = load_related(
        duel,
        "pairings",
        duel.pairings.select_related("first", "second").order_by("position", "id"),
    )
    duel._pairing_rows = cached
    return cached


def visible_duel_matches(duel, user):
    pairings = _duel_pairings(duel)
    if duel.results_public or duel.event.archive_visibility or _is_owner(duel.event, user):
        return [_match_payload(pairing) for pairing in pairings]
    visible_ids = {row.id for row in _visible_paid_rows(duel.event, False, user)}
    return [
        _match_payload(pairing)
        for pairing in pairings
        if pairing.first_id in visible_ids or pairing.second_id in visible_ids
    ]


def unpaired_pool(duel):
    from .service_event_read import paid_reservations

    paired_ids = set()
    for pairing in _duel_pairings(duel):
        paired_ids.add(pairing.first_id)
        paired_ids.add(pairing.second_id)
    return [
        _person(row)
        for row in paid_reservations(duel.event)
        if row.id not in paired_ids
    ]


def duel_payload(duel, user):
    payload = test_payload(duel)
    payload["matches"] = visible_duel_matches(duel, user)
    payload["pool"] = unpaired_pool(duel) if _is_owner(duel.event, user) else []
    return payload


def _parse_pair_ids(first_id, second_id):
    try:
        first = int(first_id)
        second = int(second_id)
    except (TypeError, ValueError):
        raise ValueError("2人を選んでください。")
    if first == second:
        raise ValueError("同じ人同士では対戦できません。")
    return first, second


def _locked_paid(event, ids):
    rows = list(
        EventReservation.objects.select_for_update()
        .filter(id__in=ids)
        .order_by("id")
    )
    found = {row.id: row for row in rows}
    if len(found) != len(set(ids)):
        raise ValueError("支払い済みの予約だけ対戦にできます。")
    for row in rows:
        if (
            row.event_id != event.id
            or row.is_deleted
            or row.canceled
            or row.status != EventReservation.Status.PAID
        ):
            raise ValueError("支払い済みの予約だけ対戦にできます。")
    return found


def _ensure_free(ids):
    if Pairing.objects.filter(
        Q(first_id__in=ids) | Q(second_id__in=ids)
    ).exists():
        raise ValueError("すでに対戦が決まっている人がいます。")


def _next_position(duel):
    current = (
        duel.pairings.order_by("-position").values_list("position", flat=True).first()
    )
    return (current or 0) + 1


def _duel_label(outcome, _opponent_name):
    return outcome[:80]


def _write_duel_records(pairing):
    sides = (
        (pairing.first, pairing.second),
        (pairing.second, pairing.first),
    )
    for person, opponent in sides:
        if pairing.drawn:
            outcome = "引き分け"
        elif person.id == pairing.winner_id:
            outcome = "勝ち"
        else:
            outcome = "負け"
        note = (pairing.note or "").strip()
        details = [{"label": "勝因", "value": note}] if pairing.winner_id and note else []
        _sync_member_record(
            person,
            _duel_label(outcome, opponent.full_name),
            MemberRecord.Kind.DUEL,
            details,
        )


def _clear_duel_records(pairing):
    MemberRecord.objects.filter(
        reservation_id__in=[pairing.first_id, pairing.second_id],
        kind=MemberRecord.Kind.DUEL,
        division__isnull=True,
        bracket__isnull=True,
    ).delete()


def _renumber_pairings(duel):
    for index, pairing in enumerate(
        list(duel.pairings.order_by("position", "id")),
        start=1,
    ):
        if pairing.position != index:
            pairing.position = index
            pairing.save(update_fields=["position"])


@transaction.atomic
def pair_duel(duel, first_id, second_id):
    first, second = _parse_pair_ids(first_id, second_id)
    _locked_paid(duel.event, [first, second])
    _ensure_free([first, second])
    try:
        Pairing.objects.create(
            duel=duel,
            position=_next_position(duel),
            first_id=first,
            second_id=second,
        )
    except IntegrityError:
        raise ValueError("すでに対戦が決まっている人がいます。")


@transaction.atomic
def pair_duel_rest(duel):
    paired_ids = set()
    for first_id, second_id in duel.pairings.values_list("first_id", "second_id"):
        paired_ids.add(first_id)
        paired_ids.add(second_id)
    free_ids = list(
        _paid_rows(duel.event)
        .exclude(id__in=paired_ids)
        .order_by("id")
        .values_list("id", flat=True)
    )
    if len(free_ids) % 2 != 0:
        raise ValueError(
            "ランダムに組むには、予約をあと1件取るか、予約を1件キャンセルして偶数にしてください。"
        )
    if len(free_ids) < 2:
        raise ValueError("対戦できる人が2人未満です。")
    locked = _locked_paid(duel.event, free_ids)
    _ensure_free(free_ids)
    people = list(locked.values())
    if len(people) % 2 != 0:
        raise ValueError(
            "ランダムに組むには、予約をあと1件取るか、予約を1件キャンセルして偶数にしてください。"
        )
    random.shuffle(people)
    position = _next_position(duel) - 1
    try:
        for index in range(0, len(people) - 1, 2):
            position += 1
            Pairing.objects.create(
                duel=duel,
                position=position,
                first=people[index],
                second=people[index + 1],
            )
    except IntegrityError:
        raise ValueError("すでに対戦が決まっている人がいます。")


@transaction.atomic
def unpair_duel(duel, pairing_id):
    try:
        pairing_key = int(pairing_id)
    except (TypeError, ValueError):
        raise ValueError("試合が見つかりません。")
    pairing = (
        Pairing.objects.select_for_update()
        .filter(duel=duel, id=pairing_key)
        .first()
    )
    if pairing is None:
        raise ValueError("試合が見つかりません。")
    _clear_duel_records(pairing)
    pairing.delete()
    _renumber_pairings(duel)


@transaction.atomic
def set_duel_winner(duel, pairing_id, winner_value):
    try:
        pairing_key = int(pairing_id)
    except (TypeError, ValueError):
        raise ValueError("試合が見つかりません。")
    pairing = (
        Pairing.objects.select_for_update()
        .select_related("first", "second")
        .filter(duel=duel, id=pairing_key)
        .first()
    )
    if pairing is None:
        raise ValueError("試合が見つかりません。")
    raw = "" if winner_value is None else str(winner_value).strip()
    if raw == "" or raw == "clear":
        pairing.winner = None
        pairing.drawn = False
        pairing.note = ""
        pairing.save(update_fields=["winner", "drawn", "note"])
        _clear_duel_records(pairing)
        return
    if raw == "draw":
        pairing.winner = None
        pairing.drawn = True
        pairing.note = ""
        pairing.save(update_fields=["winner", "drawn", "note"])
        _write_duel_records(pairing)
        return
    try:
        winner_id = int(raw)
    except (TypeError, ValueError):
        raise ValueError("勝った人はこの試合の2人から選んでください。")
    if winner_id not in {pairing.first_id, pairing.second_id}:
        raise ValueError("勝った人はこの試合の2人から選んでください。")
    pairing.winner_id = winner_id
    pairing.drawn = False
    pairing.save(update_fields=["winner", "drawn"])
    _write_duel_records(pairing)


def _duel_pairing(duel, pairing_id):
    try:
        pairing_key = int(pairing_id)
    except (TypeError, ValueError):
        raise ValueError("試合が見つかりません。")
    pairing = (
        Pairing.objects.select_for_update()
        .select_related("first", "second")
        .filter(duel=duel, id=pairing_key)
        .first()
    )
    if pairing is None:
        raise ValueError("試合が見つかりません。")
    return pairing


@transaction.atomic
def set_duel_note(duel, pairing_id, note):
    pairing = _duel_pairing(duel, pairing_id)
    if pairing.winner_id is None:
        raise ValueError("勝ちが決まってから理由を書けます。")
    text = str(note or "").strip()
    if len(text) > 200:
        raise ValueError("理由は200文字以内にしてください。")
    pairing.note = text
    pairing.save(update_fields=["note"])
    _write_duel_records(pairing)


def sync_duel_winner_from_record(record):
    if not record.reservation_id:
        return
    pairing = (
        Pairing.objects.filter(
            Q(first_id=record.reservation_id) | Q(second_id=record.reservation_id)
        )
        .select_related("duel")
        .first()
    )
    if pairing is None:
        return
    text = (record.result or "").strip()
    if text.startswith("勝ち"):
        set_duel_winner(pairing.duel, pairing.id, record.reservation_id)
        return
    if text.startswith("負け"):
        other = (
            pairing.second_id
            if pairing.first_id == record.reservation_id
            else pairing.first_id
        )
        set_duel_winner(pairing.duel, pairing.id, other)
        return
    if text.startswith("引き分け"):
        set_duel_winner(pairing.duel, pairing.id, "draw")
        return
    if text == "":
        set_duel_winner(pairing.duel, pairing.id, "")
        return
    raise ValueError("対戦の結果は「勝ち」「負け」「引き分け」で入力してください。")
