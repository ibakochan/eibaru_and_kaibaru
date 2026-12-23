"""Age and gender on lesson and event bookings.

Visitor and trial bookings store the values the booker entered.
Member bookings show the member's current age and gender.
"""

from .discounts import calculate_age


def parse_age(raw_age, *, required=False):
    if raw_age is None or str(raw_age).strip() == "":
        if required:
            raise ValueError("年齢を入力してください。")
        return None

    if isinstance(raw_age, bool):
        raise ValueError("年齢の形式が正しくありません。")

    if isinstance(raw_age, float):
        if not raw_age.is_integer():
            raise ValueError("年齢の形式が正しくありません。")
        raw_age = int(raw_age)

    try:
        age = int(str(raw_age).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("年齢の形式が正しくありません。") from exc

    if age < 0 or age > 120:
        raise ValueError("年齢は0〜120で入力してください。")

    return age


def parse_gender(raw_gender, *, required=False):
    gender = str(raw_gender or "").strip()
    if not gender:
        if required:
            raise ValueError("性別を入力してください。")
        return ""
    if gender not in ("male", "female"):
        raise ValueError("性別の指定が正しくありません。")
    return gender


def parse_required_age_gender(raw_age, raw_gender):
    return parse_age(raw_age, required=True), parse_gender(raw_gender, required=True)


def reservation_age_and_gender(reservation):
    member = None
    if getattr(reservation, "member_id", None):
        member = getattr(reservation, "member", None)

    stored_age = getattr(reservation, "age", None)
    stored_gender = getattr(reservation, "gender", "") or ""

    if member is None:
        return stored_age, stored_gender

    age = calculate_age(getattr(member, "birth_date", None))
    gender = getattr(member, "gender", None) or ""
    if age is None:
        age = stored_age
    if not gender:
        gender = stored_gender
    return age, gender


def reservation_person_fields(reservation):
    age, gender = reservation_age_and_gender(reservation)
    return {
        "age": age,
        "gender": gender,
    }
