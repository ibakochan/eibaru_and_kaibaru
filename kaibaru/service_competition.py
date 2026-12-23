from django.db import IntegrityError, transaction
from django.db.models import Prefetch

from .models import Division, DivisionEntry, EventPrice, MemberRecord
from .service_event_read import load_related, paid_reservations
from .service_member_record import (
    _is_owner,
    _paid_rows,
    _person,
    _sync_member_record,
    _visible_paid_rows,
    test_payload,
)


def _clean_name(value, fallback):
    name = str(value or "").strip() or fallback
    if len(name) > 80:
        raise ValueError("名前は80文字以内にしてください。")
    return name


def _division(competition, division_id):
    try:
        key = int(division_id)
    except (TypeError, ValueError):
        raise ValueError("種目が見つかりません。")
    division = competition.divisions.filter(id=key).first()
    if division is None:
        raise ValueError("種目が見つかりません。")
    return division


def _record_name(event, division_name):
    title = (event.title or "").strip()
    return f"{title} {division_name}".strip()[:200] or "記録"


def _parse_place(place_value):
    raw = str(place_value if place_value is not None else "").strip()
    if raw == "":
        return None
    digits = ""
    for char in raw:
        if char.isdigit():
            digits += char
        elif digits:
            break
    if not digits:
        raise ValueError("順位は数字で入力してください。")
    place = int(digits)
    if place < 1:
        raise ValueError("順位は1以上にしてください。")
    return place


def _refresh_division(division):
    total = division.entries.count()
    event = division.competition.event
    record_name = _record_name(event, division.name)
    for entry in division.entries.select_related("reservation"):
        MemberRecord.objects.filter(
            reservation=entry.reservation,
            kind=MemberRecord.Kind.INDIVIDUAL_COMPETITION,
            division__isnull=True,
        ).delete()
        label = f"{entry.place}位 / {total}人" if entry.place else ""
        _sync_member_record(
            entry.reservation,
            label,
            MemberRecord.Kind.INDIVIDUAL_COMPETITION,
            [],
            division=division,
            record_name=record_name,
        )


def competition_payload(competition, user):
    payload = test_payload(competition)
    owner = _is_owner(competition.event, user)
    event = competition.event
    divisions = load_related(
        competition,
        "divisions",
        competition.divisions.prefetch_related(
            Prefetch(
                "entries",
                queryset=DivisionEntry.objects.select_related("reservation").order_by(
                    "position", "id"
                ),
            )
        ).order_by("position", "id"),
    )
    visible_ids = set()
    if not owner and not competition.results_public and not event.archive_visibility:
        visible_ids = {row.id for row in _visible_paid_rows(event, False, user)}
        divisions = [
            division
            for division in divisions
            if any(entry.reservation_id in visible_ids for entry in division.entries.all())
        ]
    payload["divisions"] = []
    for division in divisions:
        entries = []
        for entry in division.entries.all():
            if (
                not owner
                and not competition.results_public
                and not event.archive_visibility
                and entry.reservation_id not in visible_ids
            ):
                continue
            person = _person(entry.reservation)
            person["place"] = entry.place
            entries.append(person)
        entries.sort(key=lambda item: (item["place"] is None, item["place"] or 0, item["full_name"]))
        payload["divisions"].append({
            "id": division.id,
            "name": division.name,
            "position": division.position,
            "entries": entries,
        })
    payload["prices"] = []
    payload["pool"] = []
    if owner:
        for price in load_related(
            event,
            "prices",
            event.prices.prefetch_related("divisions").order_by("position", "id"),
        ):
            payload["prices"].append({
                "id": price.id,
                "name": price.name,
                "amount": price.amount,
                "division_ids": [item.id for item in price.divisions.all()],
            })
        payload["pool"] = [_person(row) for row in paid_reservations(event)]
    return payload


@transaction.atomic
def create_division(competition, name):
    count = competition.divisions.count()
    if count >= 30:
        raise ValueError("種目は30件までです。")
    position = (competition.divisions.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    from .club_language import pick

    club = competition.event.club
    cleaned = _clean_name(
        name,
        pick(club, f"種目{count + 1}", f"Event {count + 1}"),
    )
    if competition.divisions.filter(name=cleaned).exists():
        raise ValueError("同じ名前の種目がすでにあります。")
    Division.objects.create(competition=competition, name=cleaned, position=position)


@transaction.atomic
def rename_division(competition, division_id, name):
    division = _division(competition, division_id)
    cleaned = _clean_name(name, division.name)
    if competition.divisions.filter(name=cleaned).exclude(id=division.id).exists():
        raise ValueError("同じ名前の種目がすでにあります。")
    division.name = cleaned
    division.save(update_fields=["name"])
    _refresh_division(division)


@transaction.atomic
def remove_division(competition, division_id):
    division = _division(competition, division_id)
    MemberRecord.objects.filter(division=division).delete()
    division.delete()


@transaction.atomic
def set_division_price(competition, price_id, division_id, included):
    division = _division(competition, division_id)
    try:
        key = int(price_id)
    except (TypeError, ValueError):
        raise ValueError("料金が見つかりません。")
    price = EventPrice.objects.filter(id=key, event_id=competition.event_id).first()
    if price is None:
        raise ValueError("料金が見つかりません。")
    if included is True or included == "true" or included == 1 or included == "1":
        price.divisions.add(division)
    else:
        price.divisions.remove(division)


@transaction.atomic
def enter_division(competition, division_id, reservation_id):
    division = _division(competition, division_id)
    try:
        key = int(reservation_id)
    except (TypeError, ValueError):
        raise ValueError("予約が見つかりません。")
    reservation = _paid_rows(competition.event).filter(id=key).first()
    if reservation is None:
        raise ValueError("支払い済みの予約だけ種目に入れられます。")
    if division.entries.filter(reservation=reservation).exists():
        raise ValueError("この人はすでにこの種目に入っています。")
    position = (division.entries.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    DivisionEntry.objects.create(
        division=division,
        reservation=reservation,
        position=position,
    )
    _refresh_division(division)


def _reservation_ids(values):
    if isinstance(values, (str, int)):
        values = [values]
    if not isinstance(values, (list, tuple)):
        raise ValueError("参加者を選んでください。")
    ids = []
    seen = set()
    for value in values:
        try:
            key = int(value)
        except (TypeError, ValueError):
            raise ValueError("参加者が見つかりません。")
        if key in seen:
            continue
        seen.add(key)
        ids.append(key)
    if not ids:
        raise ValueError("参加者を選んでください。")
    return ids


def _person_label(reservation):
    name = str(reservation.full_name or "").strip()
    return f"{name}さん" if name else "この人"


@transaction.atomic
def enter_many(competition, division_id, reservation_ids):
    division = _division(competition, division_id)
    ids = _reservation_ids(reservation_ids)
    already = set(
        division.entries.filter(reservation_id__in=ids).values_list("reservation_id", flat=True)
    )
    reservations = []
    for reservation_id in ids:
        if reservation_id in already:
            continue
        reservation = _paid_rows(competition.event).filter(id=reservation_id).first()
        if reservation is None:
            row = competition.event.reservations.filter(id=reservation_id).first()
            label = _person_label(row) if row is not None else "この人"
            raise ValueError(f"{label}は支払い済みの予約だけ種目に入れられます。")
        reservations.append(reservation)
    if not reservations:
        return
    position = (division.entries.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    for reservation in reservations:
        try:
            DivisionEntry.objects.create(
                division=division,
                reservation=reservation,
                position=position,
            )
        except IntegrityError:
            raise ValueError(f"{_person_label(reservation)}はすでにこの種目に入っています。")
        position += 1
    _refresh_division(division)


@transaction.atomic
def leave_division(competition, division_id, reservation_id):
    division = _division(competition, division_id)
    try:
        key = int(reservation_id)
    except (TypeError, ValueError):
        raise ValueError("参加者が見つかりません。")
    entry = division.entries.filter(reservation_id=key).first()
    if entry is None:
        raise ValueError("参加者が見つかりません。")
    entry.delete()
    MemberRecord.objects.filter(reservation_id=key, division=division).delete()
    if not DivisionEntry.objects.filter(reservation_id=key, division__competition=competition).exists():
        MemberRecord.objects.filter(
            reservation_id=key,
            kind=MemberRecord.Kind.INDIVIDUAL_COMPETITION,
            division__isnull=True,
        ).delete()
    _refresh_division(division)


@transaction.atomic
def set_division_place(competition, division_id, reservation_id, place_value):
    division = _division(competition, division_id)
    try:
        key = int(reservation_id)
    except (TypeError, ValueError):
        raise ValueError("参加者が見つかりません。")
    place = _parse_place(place_value)
    entries = list(
        DivisionEntry.objects.select_for_update()
        .filter(division=division)
        .order_by("id")
    )
    entry = next((item for item in entries if item.reservation_id == key), None)
    if entry is None:
        raise ValueError("この人はこの種目に入っていません。")
    total = len(entries)
    if place is not None and place > total:
        raise ValueError(f"順位は1から{total}までです。")
    old = entry.place
    if place == old:
        return
    if place is None:
        entry.place = None
        entry.save(update_fields=["place"])
        _refresh_division(division)
        return
    _insert_place(entries, entry, old, place, total)
    _refresh_division(division)


def _insert_place(entries, entry, old, place, total):
    """Put this person at place, moving whoever already has it one rank back."""
    taken = any(item.id != entry.id and item.place == place for item in entries)
    if not taken:
        entry.place = place
        entry.save(update_fields=["place"])
        return
    if old is None:
        shifting = [
            item for item in entries
            if item.place is not None and item.place >= place
        ]
        if shifting and max(item.place for item in shifting) + 1 > total:
            raise ValueError(f"後ろの順位をずらすと{total}位を超えます。")
        shifting.sort(key=lambda item: item.place, reverse=True)
        for item in shifting:
            item.place += 1
            item.save(update_fields=["place"])
    elif place < old:
        entry.place = None
        entry.save(update_fields=["place"])
        shifting = [
            item for item in entries
            if item.id != entry.id and item.place is not None and place <= item.place < old
        ]
        shifting.sort(key=lambda item: item.place, reverse=True)
        for item in shifting:
            item.place += 1
            item.save(update_fields=["place"])
    else:
        entry.place = None
        entry.save(update_fields=["place"])
        shifting = [
            item for item in entries
            if item.id != entry.id and item.place is not None and old < item.place <= place
        ]
        shifting.sort(key=lambda item: item.place)
        for item in shifting:
            item.place -= 1
            item.save(update_fields=["place"])
    entry.place = place
    entry.save(update_fields=["place"])
