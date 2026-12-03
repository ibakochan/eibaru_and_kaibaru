"""Platform billing: what a club owner pays Kaibaru.

Separate from member subscriptions. One Stripe subscription per owner.
The 2,980 price stays at quantity 1 while any club remains. Each extra
club is one quantity of the 1,490 price. Member headcount is pooled:
the first 100 at 100 yen, the rest at 50 yen. One live custom domain
is 500 yen, and each further live domain is 250 yen.

A higher quantity is prorated for the days left in the period and that
line is added to the next invoice. A lower quantity is not credited.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

import stripe
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .club_access import FIRST_OF_MONTH_BLOCKED
from .models import (
    Club,
    ClubSubscriptionMutation,
    Member,
    PlatformClub,
    PlatformSubscription,
)
from .service_connected_account import mirror_connected_account
from .tasks_emails import (
    send_club_deleted_emails,
    send_platform_club_added_email,
    send_platform_cycle_paid_email,
    send_subscription_activated_emails,
)

logger = logging.getLogger(__name__)

OPEN_STATUSES = [
    ClubSubscriptionMutation.Status.PENDING,
    ClubSubscriptionMutation.Status.PROCESSING,
]
PAYMENT_WINDOW = timedelta(days=1)
PAYMENT_WINDOW_BLOCKED = (
    "請求日の前後1日は変更できません。別の日にお試しください。"
)
MEMBER_DELETE_BLOCKED = (
    "請求日の前後1日は会員を削除できません。別の日にお試しください。"
)
IN_PROGRESS = "別の変更処理が進行中です。完了してから再度お試しください。"
BUSY = "処理中です。しばらくしてから再度お試しください。"
REMOVAL_CLUB = "club"
REMOVAL_SUBSCRIPTION = "subscription"

CLUB_BASE_YEN = 2980
CLUB_EXTRA_YEN = 1490
MEMBER_FULL_YEN = 100
MEMBER_REDUCED_YEN = 50
MEMBER_FULL_CAP = 100
WORKER_YEN = 500
DOMAIN_YEN = 500
DOMAIN_EXTRA_YEN = 250

_worker_price_cache = {"id": None}


def worker_price_id():
    """Resolve the ¥500/worker monthly Stripe price for STRIPE_WORKER_PRODUCT_ID."""
    configured = getattr(settings, "STRIPE_WORKER_PRICE_ID", "") or ""
    if configured:
        return configured
    if _worker_price_cache["id"]:
        return _worker_price_cache["id"]
    _stripe()
    product_id = settings.STRIPE_WORKER_PRODUCT_ID
    prices = stripe.Price.list(product=product_id, active=True, limit=20)
    for price in prices.data:
        recurring = price.get("recurring") or {}
        if (
            price.get("unit_amount") == WORKER_YEN
            and (price.get("currency") or "").lower() == "jpy"
            and recurring.get("interval") == "month"
        ):
            _worker_price_cache["id"] = price["id"]
            return price["id"]
    created = stripe.Price.create(
        product=product_id,
        unit_amount=WORKER_YEN,
        currency="jpy",
        recurring={"interval": "month"},
        nickname="Worker ¥500",
    )
    _worker_price_cache["id"] = created["id"]
    return created["id"]


def billable_member_count(clubs):
    """Members who are not salon workers (workers use the separate ¥500 fee)."""
    return Member.objects.filter(club__in=clubs, is_worker=False).count()


def billable_worker_count(clubs):
    return Member.objects.filter(club__in=clubs, is_worker=True).count()


def _next_calendar_month(day):
    if day.month == 12:
        return day.year + 1, 1
    return day.year, day.month + 1


def period_end_is_next_month(platform_sub, today=None):
    """True when the next platform charge is in the next calendar month.

    Before that, current_period_end is still this month, so the next invoice
    uses the previous month's cash. Once the period end has moved into next
    month, the next invoice uses this month's cash so far.
    """
    today = today or timezone.localdate()
    if not platform_sub or not platform_sub.current_period_end:
        return False
    period_end = timezone.localtime(platform_sub.current_period_end).date()
    year, month = _next_calendar_month(today)
    return period_end.year == year and period_end.month == month


def _legacy_period(club):
    return club.subscription_current_period_end or club.expiration_date


def _legacy_subscribed_club(user):
    """An owned club that already pays Kaibaru, from before platform rows existed."""
    clubs = [
        club
        for club in Club.objects.filter(owner_id=user.id, is_deleted=False)
        if club.stripe_subscription_id
    ]
    if not clubs:
        return None
    return max(
        clubs,
        key=lambda club: (
            1 if club.subscription_active else 0,
            _legacy_period(club) or datetime.min.replace(tzinfo=dt_timezone.utc),
        ),
    )


def _fill_period_from_stripe(platform_sub):
    _stripe()
    try:
        stripe_sub = stripe.Subscription.retrieve(platform_sub.stripe_subscription_id)
    except Exception:
        logger.exception(
            "[PLATFORM SUB] could not read subscription %s",
            platform_sub.stripe_subscription_id,
        )
        return
    customer = stripe_sub.get("customer")
    if isinstance(customer, dict):
        customer = customer.get("id")
    if customer and platform_sub.stripe_customer_id != customer:
        platform_sub.stripe_customer_id = customer
        platform_sub.save(update_fields=["stripe_customer_id", "updated_at"])
    _remember_period(platform_sub, stripe_sub)


def _link_clubs_on_subscription(platform_sub):
    """Attach owned clubs that already sit on this Stripe subscription."""
    if not platform_sub.stripe_subscription_id:
        return
    period = platform_sub.current_period_end
    clubs = Club.objects.filter(
        owner_id=platform_sub.user_id,
        is_deleted=False,
        stripe_subscription_id=platform_sub.stripe_subscription_id,
    )
    for club in clubs:
        link, _created = PlatformClub.objects.get_or_create(
            club=club,
            defaults={
                "platform_subscription": platform_sub,
                "access_until": period,
            },
        )
        if link.platform_subscription_id != platform_sub.id:
            continue
        update_fields = []
        if link.awaiting_checkout:
            link.awaiting_checkout = False
            update_fields.append("awaiting_checkout")
        if period and link.access_until != period:
            link.access_until = period
            update_fields.append("access_until")
        if update_fields:
            link.save(update_fields=update_fields)
        if (
            _created
            or club.stripe_subscription_id != platform_sub.stripe_subscription_id
            or club.subscription_current_period_end != period
        ):
            _mirror_club(
                club,
                platform_sub,
                canceling=bool(
                    platform_sub.cancel_at_period_end or link.pending_removal
                ),
            )


def ensure_platform_subscription(user):
    """Get the owner's platform subscription, creating it from a legacy club if needed.

    The first checkout creates the row. An owner who subscribed before that
    row existed gets one filled from the club's Stripe subscription, including
    current_period_end and each link's access_until.
    """
    platform_sub = (
        PlatformSubscription.objects
        .filter(user_id=user.id)
        .first()
    )
    if platform_sub and platform_sub.stripe_subscription_id:
        if not platform_sub.current_period_end:
            _fill_period_from_stripe(platform_sub)
        _link_clubs_on_subscription(platform_sub)
        return platform_sub

    legacy = _legacy_subscribed_club(user)
    if platform_sub is None and legacy is None:
        return None
    if platform_sub is None:
        platform_sub = PlatformSubscription.objects.create(user=user)
    if legacy and not platform_sub.stripe_subscription_id:
        taken = PlatformSubscription.objects.filter(
            stripe_subscription_id=legacy.stripe_subscription_id,
        ).exclude(pk=platform_sub.pk).exists()
        if not taken:
            platform_sub.stripe_subscription_id = legacy.stripe_subscription_id
            platform_sub.stripe_customer_id = legacy.stripe_customer_id
            platform_sub.current_period_end = _legacy_period(legacy)
            platform_sub.cancel_at_period_end = bool(
                legacy.subscription_cancel_at_period_end
            )
            platform_sub.status = "active" if legacy.subscription_active else platform_sub.status
            platform_sub.save()
            _fill_period_from_stripe(platform_sub)
    if platform_sub.stripe_subscription_id:
        _link_clubs_on_subscription(platform_sub)
    return platform_sub


def _next_payment_on(platform_sub):
    if not platform_sub or not platform_sub.current_period_end:
        return None
    return timezone.localtime(platform_sub.current_period_end).date().isoformat()


def _next_payment_at(platform_sub):
    """Exact period end. The proration estimate uses this, not midnight."""
    if not platform_sub or not platform_sub.current_period_end:
        return None
    return timezone.localtime(platform_sub.current_period_end).isoformat()


def _owner_billing_scope(user):
    """Subscribed clubs only. Unsubscribed clubs stay out of the next invoice."""
    platform_sub = ensure_platform_subscription(user) if user else None
    if platform_sub and platform_sub.stripe_subscription_id:
        clubs = _covered_clubs(platform_sub)
    else:
        clubs = []
    cash_club_ids = [club.id for club in clubs]
    use_current = period_end_is_next_month(platform_sub)
    return platform_sub, clubs, cash_club_ids, use_current


def _stripe_take_yen(club_ids, cash_fees):
    """1% already collected on Stripe charges for the cash-fee source month.

    This is not added to the next platform invoice. Stripe took it when the
    member invoice or reservation was paid.
    """
    from .service_paid_reservations import kaibaru_stripe_application_fee_yen

    year = cash_fees.get("cash_fee_previous_year")
    month = cash_fees.get("cash_fee_previous_month")
    if not year or not month:
        return 0
    return kaibaru_stripe_application_fee_yen(club_ids, year, month)


def clubs_pending_removal_ids(owner_id):
    """Clubs whose platform fee is already scheduled to end.

    They stay usable until the period ends, but the next invoice should
    not include their members or their domain.
    """
    if not owner_id:
        return set()
    return set(
        PlatformClub.objects.filter(
            pending_removal=True,
            platform_subscription__user_id=owner_id,
        ).values_list("club_id", flat=True)
    )


def _domain_fee_fields(user):
    """Live custom domains on this owner's clubs. Pending domains are not billed."""
    count = 0
    if user and getattr(user, "id", None):
        count = Club.objects.filter(
            owner_id=user.id,
            custom_domain_status="active",
        ).exclude(
            id__in=clubs_pending_removal_ids(user.id),
        ).count()
    extra = max(count - 1, 0)
    return {
        "domain_count": count,
        "extra_domains": extra,
        "domain_yen": DOMAIN_YEN if count else 0,
        "domain_extra_yen": extra * DOMAIN_EXTRA_YEN,
    }


def _invoice_line_price_id(line):
    price = line.get("price")
    if isinstance(price, dict):
        return price.get("id") or ""
    if isinstance(price, str):
        return price
    details = (line.get("pricing") or {}).get("price_details") or {}
    if details.get("price"):
        return details["price"]
    parent = line.get("parent") or {}
    for key in ("subscription_item_details", "invoice_item_details"):
        nested = (parent.get(key) or {}).get("price")
        if isinstance(nested, dict):
            return nested.get("id") or ""
        if isinstance(nested, str):
            return nested
    return ""


def _invoice_line_is_proration(line):
    if line.get("proration"):
        return True
    parent = line.get("parent") or {}
    for key in ("subscription_item_details", "invoice_item_details"):
        if (parent.get(key) or {}).get("proration"):
            return True
    return False


def bucket_proration_lines(lines):
    """Net the day-rate lines already waiting on the next invoice.

    Stripe writes a quantity change as a pair: a negative "Unused time on
    N" line and a positive "Remaining time on N+1" line. Only the
    difference is billed, so negative lines are added in. Each bucket is
    floored at zero after netting. Recurring lines are left out.
    """
    clubs = 0
    domains = 0
    members = 0
    club_prices = {
        settings.STRIPE_BASE_PRICE_ID,
        settings.STRIPE_BASE_PRICE_ID_REDUCED,
    }
    member_prices = {
        settings.STRIPE_MEMBER_PRICE_ID,
        settings.STRIPE_MEMBER_PRICE_ID_REDUCED,
    }
    domain_prices = {
        settings.STRIPE_CUSTOM_DOMAIN_PRICE_ID,
        settings.STRIPE_CUSTOM_DOMAIN_EXTRA_PRICE_ID,
    }
    for line in lines or []:
        if not _invoice_line_is_proration(line):
            continue
        try:
            amount = int(line.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        price_id = _invoice_line_price_id(line)
        if price_id in club_prices:
            clubs += amount
        elif price_id in member_prices:
            members += amount
        elif price_id in domain_prices:
            domains += amount
    clubs = max(clubs, 0)
    members = max(members, 0)
    domains = max(domains, 0)
    return {
        "prorated_clubs_yen": clubs,
        "prorated_domains_yen": domains,
        "prorated_members_yen": members,
        "prorated_yen": clubs + domains + members,
    }


def _preview_invoice_lines(invoice):
    lines = invoice.get("lines") if hasattr(invoice, "get") else None
    if lines is None:
        return []
    if getattr(lines, "has_more", False) and hasattr(lines, "auto_paging_iter"):
        return list(lines.auto_paging_iter())
    data = lines.get("data") if hasattr(lines, "get") else None
    return list(data or [])


def _proration_amounts(platform_sub):
    return {
        "prorated_clubs_yen": int(getattr(platform_sub, "prorated_clubs_yen", 0) or 0),
        "prorated_domains_yen": int(getattr(platform_sub, "prorated_domains_yen", 0) or 0),
        "prorated_members_yen": int(getattr(platform_sub, "prorated_members_yen", 0) or 0),
        "prorated_yen": int(getattr(platform_sub, "prorated_yen", 0) or 0),
    }


def _store_prorations(platform_sub, amounts):
    platform_sub.prorated_clubs_yen = int(amounts.get("prorated_clubs_yen") or 0)
    platform_sub.prorated_domains_yen = int(amounts.get("prorated_domains_yen") or 0)
    platform_sub.prorated_members_yen = int(amounts.get("prorated_members_yen") or 0)
    platform_sub.prorated_yen = int(amounts.get("prorated_yen") or 0)
    platform_sub.prorations_fetched_at = timezone.now()
    platform_sub.save(update_fields=[
        "prorated_clubs_yen",
        "prorated_domains_yen",
        "prorated_members_yen",
        "prorated_yen",
        "prorations_fetched_at",
        "updated_at",
    ])


def pending_platform_prorations(platform_sub):
    """Day-rate amounts Stripe will add to this owner's next invoice.

    None when Stripe could not be read. An empty bucket is a real zero.
    """
    empty = bucket_proration_lines([])
    if (
        not platform_sub
        or not platform_sub.stripe_subscription_id
        or not platform_sub.stripe_customer_id
    ):
        return empty
    _stripe()
    try:
        preview = stripe.Invoice.create_preview(
            customer=platform_sub.stripe_customer_id,
            subscription=platform_sub.stripe_subscription_id,
        )
    except Exception:
        logger.exception(
            "[PLATFORM SUB] proration preview failed id=%s",
            platform_sub.id,
        )
        return None
    return bucket_proration_lines(_preview_invoice_lines(preview))


def refresh_platform_prorations(platform_sub):
    """Read Stripe and replace the saved proration lines."""
    if not platform_sub:
        return bucket_proration_lines([])
    amounts = pending_platform_prorations(platform_sub)
    if amounts is None:
        platform_sub.prorations_fetched_at = None
        platform_sub.save(update_fields=["prorations_fetched_at", "updated_at"])
        return _proration_amounts(platform_sub)
    _store_prorations(platform_sub, amounts)
    return amounts


def clear_platform_prorations(platform_sub):
    """The pending lines were included on a paid invoice."""
    _store_prorations(platform_sub, bucket_proration_lines([]))


def platform_prorations(platform_sub):
    """Saved day-rate lines. The first read asks Stripe. Later reads do not."""
    if not platform_sub:
        return bucket_proration_lines([])
    if getattr(platform_sub, "prorations_fetched_at", None):
        return _proration_amounts(platform_sub)
    return refresh_platform_prorations(platform_sub)


def estimate_platform_bill_for_owner(user):
    """Next-cycle Kaibaru fee across every covered club under this owner."""
    from .service_cash_platform_fee import estimate_cash_platform_fees_for_clubs

    empty_cash = {
        "cash_fee_next_yen": 0,
        "cash_fee_next_base_yen": 0,
        "cash_fee_previous_year": None,
        "cash_fee_previous_month": None,
        "cash_fee_current_month_estimate_yen": 0,
        "cash_fee_current_month_base_yen": 0,
        "cash_fee_current_month_from_subscription_invoices_yen": 0,
        "cash_fee_current_month_from_expected_subscriptions_yen": 0,
        "cash_fee_current_month_from_other_invoices_yen": 0,
        "cash_fee_current_month_from_reservations_yen": 0,
    }
    empty = {
        "club_count": 0,
        "member_count": 0,
        "worker_count": 0,
        "full_price_members": 0,
        "reduced_members": 0,
        "extra_clubs": 0,
        "club_base_yen": 0,
        "club_extra_yen": 0,
        "member_full_yen": 0,
        "member_reduced_yen": 0,
        "worker_yen": 0,
        "domain_count": 0,
        "extra_domains": 0,
        "domain_yen": 0,
        "domain_extra_yen": 0,
        "subscription_yen": 0,
        "total_yen": 0,
        "stripe_application_fee_yen": 0,
        "next_payment_on": None,
        "next_payment_at": None,
        "clubs": [],
        **empty_cash,
    }
    if not user or not getattr(user, "id", None):
        return empty

    platform_sub, clubs, cash_club_ids, use_current = _owner_billing_scope(user)
    next_payment_on = _next_payment_on(platform_sub)
    next_payment_at = _next_payment_at(platform_sub)
    # While the next charge is still next month, this month's cash is unfinished.
    # The preview shows that fee only after the calendar month changes.
    if use_current:
        cash_fees = empty_cash
    else:
        cash_fees = estimate_cash_platform_fees_for_clubs(
            cash_club_ids,
            next_invoice_uses_current_month=False,
        )

    domain_fees = _domain_fee_fields(user)
    domain_yen = domain_fees["domain_yen"] + domain_fees["domain_extra_yen"]
    club_count = len(clubs)
    if club_count == 0:
        return {
            **empty,
            **cash_fees,
            **domain_fees,
            "next_payment_on": next_payment_on,
            "next_payment_at": next_payment_at,
            "clubs": [],
            "subscription_yen": domain_yen,
            "total_yen": cash_fees.get("cash_fee_next_yen", 0) + domain_yen,
            "stripe_application_fee_yen": _stripe_take_yen(cash_club_ids, cash_fees),
        }

    member_count = billable_member_count(clubs)
    worker_count = billable_worker_count(clubs)
    full_price_members = min(member_count, MEMBER_FULL_CAP)
    reduced_members = max(member_count - MEMBER_FULL_CAP, 0)
    extra_clubs = max(club_count - 1, 0)
    club_base_yen = CLUB_BASE_YEN
    club_extra_yen = extra_clubs * CLUB_EXTRA_YEN
    member_full_yen = full_price_members * MEMBER_FULL_YEN
    member_reduced_yen = reduced_members * MEMBER_REDUCED_YEN
    worker_yen = worker_count * WORKER_YEN
    subscription_yen = (
        club_base_yen
        + club_extra_yen
        + member_full_yen
        + member_reduced_yen
        + worker_yen
        + domain_yen
    )
    cash_fee_next_yen = cash_fees.get("cash_fee_next_yen", 0)
    stripe_fee_yen = _stripe_take_yen(cash_club_ids, cash_fees)
    return {
        "club_count": club_count,
        "member_count": member_count,
        "worker_count": worker_count,
        "full_price_members": full_price_members,
        "reduced_members": reduced_members,
        "extra_clubs": extra_clubs,
        "club_base_yen": club_base_yen,
        "club_extra_yen": club_extra_yen,
        "member_full_yen": member_full_yen,
        "member_reduced_yen": member_reduced_yen,
        "worker_yen": worker_yen,
        **domain_fees,
        "subscription_yen": subscription_yen,
        "total_yen": subscription_yen + cash_fee_next_yen,
        "stripe_application_fee_yen": stripe_fee_yen,
        "next_payment_on": next_payment_on,
        "next_payment_at": next_payment_at,
        "clubs": [
            {
                "id": club.id,
                "subdomain": club.subdomain,
                "custom_domain": (club.custom_domain or "").strip(),
                "custom_domain_status": club.custom_domain_status or "",
            }
            for club in clubs
        ],
        **cash_fees,
    }


def platform_billing_detail_for_owner(user):
    """Bill estimate plus members and cash invoices for the next platform invoice."""
    from .service_cash_platform_fee import list_cash_fee_line_items_for_clubs

    bill = estimate_platform_bill_for_owner(user)
    if not user or not getattr(user, "id", None):
        return {
            "platform_bill": bill,
            "members": [],
            "cash_invoices": [],
            "cash_expected": [],
            "cash_reservations": [],
            "clubs": [],
        }

    platform_sub, clubs, cash_club_ids, use_current = _owner_billing_scope(user)
    prorations = platform_prorations(platform_sub)
    bill = {
        **bill,
        **prorations,
        "total_yen": bill["total_yen"] + prorations["prorated_yen"],
    }
    members = (
        Member.objects.filter(club__in=clubs)
        .select_related("club")
        .order_by("club__subdomain", "full_name", "id")
    )
    member_rows = [
        {
            "id": member.id,
            "full_name": member.full_name,
            "club_id": member.club_id,
            "club_subdomain": member.club.subdomain,
            "club_custom_domain": (member.club.custom_domain or "").strip(),
            "is_worker": bool(member.is_worker),
        }
        for member in members
    ]
    club_rows = [
        {
            "id": club.id,
            "subdomain": club.subdomain,
            "custom_domain": (club.custom_domain or "").strip(),
        }
        for club in clubs
    ]
    if use_current:
        line_items = {
            "cash_invoices": [],
            "cash_expected": [],
            "cash_reservations": [],
            "source_year": None,
            "source_month": None,
        }
    else:
        line_items = list_cash_fee_line_items_for_clubs(
            cash_club_ids,
            next_invoice_uses_current_month=False,
        )
    return {
        "platform_bill": bill,
        "members": member_rows,
        "cash_invoices": line_items["cash_invoices"],
        "cash_expected": line_items["cash_expected"],
        "cash_reservations": line_items.get("cash_reservations") or [],
        "clubs": club_rows,
        "cash_source_year": line_items["source_year"],
        "cash_source_month": line_items["source_month"],
        "uses_current_month_cash": use_current,
    }


class PlatformActionError(Exception):
    def __init__(self, message):
        self.message = message
        super().__init__(message)


class PlatformBusy(Exception):
    pass


class _Wait(Exception):
    """Stripe is not ready for this mutation yet. Leave it open."""


def platform_subscription_lock(subscription_id, timeout=300):
    key = f"platform_sub_lock:{subscription_id}"
    token = str(uuid.uuid4())
    if not cache.add(key, token, timeout=timeout):
        raise PlatformBusy()

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                if cache.get(key) == token:
                    cache.delete(key)
            except Exception:
                logger.exception(
                    "[PLATFORM SUB] lock release failed id=%s",
                    subscription_id,
                )
            return False

    return _Lock()


def _queue_deleted_club_cleanup(club):
    from .service_deleted_club import queue_deleted_club_cleanup
    queue_deleted_club_cleanup(club)


def _stripe():
    stripe.api_key = settings.STRIPE_SECRET_KEY


def _price_ids():
    ids = [
        settings.STRIPE_BASE_PRICE_ID,
        settings.STRIPE_BASE_PRICE_ID_REDUCED,
        settings.STRIPE_MEMBER_PRICE_ID,
        settings.STRIPE_MEMBER_PRICE_ID_REDUCED,
    ]
    try:
        ids.append(worker_price_id())
    except Exception:
        logger.exception("[PLATFORM SUB] could not resolve worker price id")
    return ids


def near_payment(platform_sub):
    end = platform_sub.current_period_end
    if not end:
        return False
    return abs(timezone.now() - end) <= PAYMENT_WINDOW


def member_deletion_block_reason(club):
    """Refuse a member delete while the renewal invoice is being prepared.

    The quantity sync waits during this day, so a delete now would stay on
    the invoice that is about to be charged.
    """
    link = (
        PlatformClub.objects
        .filter(club=club, awaiting_checkout=False)
        .select_related("platform_subscription")
        .first()
    )
    if not link or not link.platform_subscription.stripe_subscription_id:
        return None
    if near_payment(link.platform_subscription):
        return MEMBER_DELETE_BLOCKED
    return None


def platform_billing_change_block_reason(club):
    """Refuse a bill change while the renewal invoice is being prepared."""
    link = (
        PlatformClub.objects
        .filter(club=club, awaiting_checkout=False)
        .select_related("platform_subscription")
        .first()
    )
    if not link or not link.platform_subscription.stripe_subscription_id:
        return None
    if near_payment(link.platform_subscription):
        return PAYMENT_WINDOW_BLOCKED
    return None


def _period_end_from_stripe(sub):
    stamp = sub.get("current_period_end")
    if not stamp:
        ends = []
        for item in sub.get("items", {}).get("data", []):
            item_end = item.get("current_period_end")
            if item_end:
                ends.append(item_end)
        stamp = max(ends) if ends else None
    if not stamp:
        return None
    return datetime.fromtimestamp(stamp, tz=dt_timezone.utc)


def _invoice_subscription_id(invoice):
    subscription_id = invoice.get("subscription")
    if subscription_id:
        return subscription_id
    parent = invoice.get("parent") or {}
    details = parent.get("subscription_details") or {}
    return details.get("subscription")


def _price_id_of(item):
    price = item["price"]
    if isinstance(price, str):
        return price
    return price["id"]


def _links(platform_sub):
    links = list(platform_sub.clubs.all())
    clubs = {
        club.id: club
        for club in Club.all_objects.filter(id__in=[link.club_id for link in links])
    }
    return [
        (link, clubs[link.club_id])
        for link in links
        if link.club_id in clubs
    ]


def _is_covered(link, club):
    """Clubs scheduled for deletion are left out of the next invoice."""
    return (
        not link.awaiting_checkout
        and not link.pending_removal
        and not club.is_deleted
    )


def _covered_clubs(platform_sub):
    return [club for link, club in _links(platform_sub) if _is_covered(link, club)]


def _desired_quantities(platform_sub):
    clubs = _covered_clubs(platform_sub)
    if not clubs:
        return {}
    member_count = billable_member_count(clubs)
    worker_count = billable_worker_count(clubs)
    quantities = {settings.STRIPE_BASE_PRICE_ID: 1}
    extra_clubs = len(clubs) - 1
    if extra_clubs > 0:
        quantities[settings.STRIPE_BASE_PRICE_ID_REDUCED] = extra_clubs
    full_price_members = min(member_count, 100)
    reduced_members = max(member_count - 100, 0)
    if full_price_members:
        quantities[settings.STRIPE_MEMBER_PRICE_ID] = full_price_members
    if reduced_members:
        quantities[settings.STRIPE_MEMBER_PRICE_ID_REDUCED] = reduced_members
    if worker_count:
        quantities[worker_price_id()] = worker_count
    return quantities


def _mirror_club(club, platform_sub, *, canceling):
    club.stripe_subscription_id = platform_sub.stripe_subscription_id
    if platform_sub.stripe_customer_id:
        club.stripe_customer_id = platform_sub.stripe_customer_id
    club.subscription_active = platform_sub.status in ("active", "trialing")
    club.subscription_cancel_at_period_end = canceling
    club.subscription_current_period_end = platform_sub.current_period_end
    update_fields = [
        "stripe_subscription_id",
        "stripe_customer_id",
        "subscription_active",
        "subscription_cancel_at_period_end",
        "subscription_current_period_end",
    ]
    if platform_sub.current_period_end:
        club.expiration_date = platform_sub.current_period_end
        update_fields.append("expiration_date")
    club.save(update_fields=update_fields)


def _remember_period(platform_sub, stripe_sub):
    period_end = _period_end_from_stripe(stripe_sub)
    platform_sub.status = stripe_sub.get("status") or platform_sub.status
    platform_sub.cancel_at_period_end = bool(
        stripe_sub.get("cancel_at_period_end")
    )
    if period_end:
        platform_sub.current_period_end = period_end
    platform_sub.save(
        update_fields=[
            "status",
            "cancel_at_period_end",
            "current_period_end",
            "updated_at",
        ]
    )


def _ensure_customer(platform_sub, user, club):
    if platform_sub.stripe_customer_id:
        return platform_sub.stripe_customer_id
    customer = stripe.Customer.create(
        email=getattr(user, "email", None) or None,
        name=(
            user.get_full_name()
            or club.title
            or club.subdomain
            or ""
        )[:200],
        metadata={"user_id": str(user.id)},
    )
    platform_sub.stripe_customer_id = customer.id
    platform_sub.save(update_fields=["stripe_customer_id", "updated_at"])
    return customer.id


def _get_or_create_platform_sub(user):
    platform_sub, _created = PlatformSubscription.objects.get_or_create(
        user=user,
    )
    return platform_sub


def _open_mutations(platform_sub):
    return ClubSubscriptionMutation.objects.filter(
        platform_subscription=platform_sub,
        status__in=OPEN_STATUSES,
    ).order_by("created_at")


def _assert_can_start(platform_sub, mutation_type, club):
    if near_payment(platform_sub):
        raise PlatformActionError(PAYMENT_WINDOW_BLOCKED)
    same = None
    for mutation in _open_mutations(platform_sub):
        if mutation.type == ClubSubscriptionMutation.MutationType.DELETE_CLUB:
            continue
        if mutation.type == mutation_type and mutation.club_id == getattr(club, "id", None):
            same = mutation
            continue
        raise PlatformActionError(IN_PROGRESS)
    return same


def _create_mutation(platform_sub, mutation_type, club):
    return ClubSubscriptionMutation.objects.create(
        platform_subscription=platform_sub,
        club=club,
        type=mutation_type,
        status=ClubSubscriptionMutation.Status.PROCESSING,
        payload={},
    )


def _checkout_line_items(platform_sub, extra_club):
    quantities = _desired_quantities(platform_sub)
    if not quantities:
        quantities = _quantities_for_clubs([extra_club])
    return _line_items_from_quantities(quantities)


def _apply_local(mutation):
    if mutation.local_state_applied:
        return
    platform_sub = mutation.platform_subscription
    club = Club.all_objects.filter(id=mutation.club_id).first() if mutation.club_id else None

    if mutation.type == ClubSubscriptionMutation.MutationType.ADD_CLUB:
        link, _created = PlatformClub.objects.get_or_create(
            club=club,
            defaults={"platform_subscription": platform_sub},
        )
        if link.platform_subscription_id != platform_sub.id:
            raise PlatformActionError("このクラブは別の契約に入っています。")
        if platform_sub.stripe_subscription_id:
            link.awaiting_checkout = False
            link.pending_removal = False
            link.removal_kind = ""
            link.access_until = platform_sub.current_period_end
            link.save(
                update_fields=[
                    "awaiting_checkout",
                    "pending_removal",
                    "removal_kind",
                    "access_until",
                ]
            )
            for other, _other_club in _links(platform_sub):
                if other.removal_kind == REMOVAL_SUBSCRIPTION:
                    other.removal_kind = REMOVAL_CLUB
                    other.pending_removal = True
                    other.access_until = platform_sub.current_period_end
                    other.save(
                        update_fields=[
                            "removal_kind",
                            "pending_removal",
                            "access_until",
                        ]
                    )
            platform_sub.cancel_at_period_end = False
            platform_sub.save(update_fields=["cancel_at_period_end", "updated_at"])
            _mirror_club(club, platform_sub, canceling=False)
            mirror_connected_account(platform_sub, clubs=[club])
        else:
            link.awaiting_checkout = True
            link.pending_removal = False
            link.removal_kind = ""
            link.save(
                update_fields=[
                    "awaiting_checkout",
                    "pending_removal",
                    "removal_kind",
                ]
            )

    elif mutation.type == ClubSubscriptionMutation.MutationType.REMOVE_CLUB:
        link = PlatformClub.objects.get(club=club, platform_subscription=platform_sub)
        link.pending_removal = True
        link.removal_kind = REMOVAL_CLUB
        link.access_until = platform_sub.current_period_end
        link.save(update_fields=["pending_removal", "removal_kind", "access_until"])
        _mirror_club(club, platform_sub, canceling=True)

    elif mutation.type == ClubSubscriptionMutation.MutationType.RESUME_CLUB:
        link = PlatformClub.objects.get(club=club, platform_subscription=platform_sub)
        link.pending_removal = False
        link.removal_kind = ""
        link.access_until = None
        link.save(update_fields=["pending_removal", "removal_kind", "access_until"])
        _mirror_club(club, platform_sub, canceling=False)

    elif mutation.type == ClubSubscriptionMutation.MutationType.CANCEL_SUBSCRIPTION:
        link = PlatformClub.objects.get(club=club, platform_subscription=platform_sub)
        platform_sub.cancel_at_period_end = True
        platform_sub.save(update_fields=["cancel_at_period_end", "updated_at"])
        link.pending_removal = True
        link.removal_kind = REMOVAL_SUBSCRIPTION
        link.access_until = platform_sub.current_period_end
        link.save(update_fields=["pending_removal", "removal_kind", "access_until"])
        _mirror_club(club, platform_sub, canceling=True)

    elif mutation.type == ClubSubscriptionMutation.MutationType.RESUME_SUBSCRIPTION:
        platform_sub.cancel_at_period_end = False
        platform_sub.save(update_fields=["cancel_at_period_end", "updated_at"])
        for link, linked_club in _links(platform_sub):
            if link.removal_kind != REMOVAL_SUBSCRIPTION:
                continue
            link.pending_removal = False
            link.removal_kind = ""
            link.access_until = None
            link.save(
                update_fields=["pending_removal", "removal_kind", "access_until"]
            )
            _mirror_club(linked_club, platform_sub, canceling=False)

    mutation.local_state_applied = True
    mutation.save(update_fields=["local_state_applied"])


def split_quantity_changes(existing, price_ids, desired):
    """Split a quantity update into raises and cuts.

    The target quantity is absolute. A price that already matches is
    omitted, so repeating the same update does not create another
    proration. A new price counts as a raise from zero.
    """
    increases = []
    decreases = []
    for price_id in price_ids:
        target = int(desired.get(price_id, 0) or 0)
        item = existing.get(price_id)
        current = int(item["quantity"]) if item else 0
        if target == current:
            continue
        if target > current:
            if item:
                increases.append({"id": item["id"], "quantity": target})
            else:
                increases.append({"price": price_id, "quantity": target})
            continue
        if not item:
            continue
        if target <= 0:
            decreases.append({"id": item["id"], "deleted": True})
        else:
            decreases.append({"id": item["id"], "quantity": target})
    return increases, decreases


def quantity_change_key(prefix, changes):
    parts = []
    for change in changes:
        if change.get("deleted"):
            parts.append(f"del-{change['id']}")
        elif "id" in change:
            parts.append(f"{change['id']}-to-{change['quantity']}")
        else:
            parts.append(f"new-{change['price']}-to-{change['quantity']}")
    return f"{prefix}-{'-'.join(parts)}"[:255]


def apply_quantity_changes(subscription_id, increases, decreases, *, up_key, down_key):
    """Raise quantities onto the next invoice. Cuts are applied without credit.

    Each call is one Stripe request with its own idempotency key, so a
    retry of the same change does not add a second proration line.
    """
    if decreases:
        stripe.Subscription.modify(
            subscription_id,
            items=decreases,
            proration_behavior="none",
            idempotency_key=down_key,
        )
    if increases:
        stripe.Subscription.modify(
            subscription_id,
            items=increases,
            proration_behavior="create_prorations",
            idempotency_key=up_key,
        )


def _apply_quantities(platform_sub, mutation):
    if not platform_sub.stripe_subscription_id:
        raise _Wait()
    desired = _desired_quantities(platform_sub)
    if not desired:
        return
    stripe_sub = stripe.Subscription.retrieve(platform_sub.stripe_subscription_id)
    existing = {
        _price_id_of(item): item
        for item in stripe_sub["items"]["data"]
    }
    increases, decreases = split_quantity_changes(existing, _price_ids(), desired)
    if not increases and not decreases:
        return
    apply_quantity_changes(
        platform_sub.stripe_subscription_id,
        increases,
        decreases,
        up_key=quantity_change_key(f"platform-mut-{mutation.id}-up", increases),
        down_key=quantity_change_key(f"platform-mut-{mutation.id}-down", decreases),
    )
    if increases:
        refresh_platform_prorations(platform_sub)


def _set_cancel_flag(platform_sub, mutation, cancel):
    if not platform_sub.stripe_subscription_id:
        raise _Wait()
    stripe.Subscription.modify(
        platform_sub.stripe_subscription_id,
        cancel_at_period_end=cancel,
        idempotency_key=f"platform_mut_{mutation.id}_cancel_{int(cancel)}",
    )
    platform_sub.cancel_at_period_end = cancel
    platform_sub.save(update_fields=["cancel_at_period_end", "updated_at"])


def _apply_stripe(mutation):
    platform_sub = mutation.platform_subscription
    if (
        mutation.type == ClubSubscriptionMutation.MutationType.SYNC_MEMBERS
        and near_payment(platform_sub)
    ):
        raise _Wait()

    if mutation.type == ClubSubscriptionMutation.MutationType.ADD_CLUB:
        if not platform_sub.stripe_subscription_id:
            _finish_checkout_mutation(mutation)
            platform_sub.refresh_from_db()
            if not platform_sub.stripe_subscription_id:
                raise _Wait()
        else:
            stripe_sub = stripe.Subscription.retrieve(
                platform_sub.stripe_subscription_id
            )
            if stripe_sub.get("cancel_at_period_end"):
                _set_cancel_flag(platform_sub, mutation, False)
            _apply_quantities(platform_sub, mutation)
            _notify_extra_club_added(platform_sub, mutation.club_id)
        return

    if mutation.type == ClubSubscriptionMutation.MutationType.CANCEL_SUBSCRIPTION:
        _set_cancel_flag(platform_sub, mutation, True)
        return

    if mutation.type == ClubSubscriptionMutation.MutationType.RESUME_SUBSCRIPTION:
        _set_cancel_flag(platform_sub, mutation, False)
        _apply_quantities(platform_sub, mutation)
        _apply_domain_quantity(mutation)
        return

    if mutation.type in (
        ClubSubscriptionMutation.MutationType.REMOVE_CLUB,
        ClubSubscriptionMutation.MutationType.RESUME_CLUB,
    ):
        _apply_quantities(platform_sub, mutation)
        _apply_domain_quantity(mutation)
        return

    if mutation.type == ClubSubscriptionMutation.MutationType.SYNC_DOMAIN:
        _apply_domain_quantity(mutation)
        return

    if mutation.type == ClubSubscriptionMutation.MutationType.DELETE_CLUB:
        raise _Wait()

    if mutation.type in (
        ClubSubscriptionMutation.MutationType.SYNC_MEMBERS,
        ClubSubscriptionMutation.MutationType.MEMBER_QUANTITY,
        ClubSubscriptionMutation.MutationType.SYNC_WORKERS,
        ClubSubscriptionMutation.MutationType.WORKER_QUANTITY,
    ):
        _apply_quantities(platform_sub, mutation)
        return

    _apply_quantities(platform_sub, mutation)


def _apply_domain_quantity(mutation):
    from .service_custom_domain import CustomDomainError, sync_custom_domain_fee

    try:
        sync_custom_domain_fee(mutation.platform_subscription.user_id)
    except CustomDomainError:
        logger.info(
            "[PLATFORM SUB] domain sync has no subscription mutation=%s",
            mutation.id,
        )


def _finish_checkout_mutation(mutation):
    session_id = (mutation.payload or {}).get("checkout_session_id")
    if not session_id:
        raise _Wait()
    session = stripe.checkout.Session.retrieve(session_id)
    if session.get("status") == "open":
        raise _Wait()
    if session.get("status") == "expired":
        _fail_add_checkout(mutation)
        return
    _checkout_completed_locked(session)


def _fail_add_checkout(mutation):
    club_id = mutation.club_id
    if club_id:
        PlatformClub.objects.filter(
            club_id=club_id,
            awaiting_checkout=True,
            platform_subscription=mutation.platform_subscription,
        ).delete()
    mutation.status = ClubSubscriptionMutation.Status.FAILED
    mutation.processed_at = timezone.now()
    mutation.save(update_fields=["status", "processed_at"])


def _mark_succeeded(mutation):
    mutation.status = ClubSubscriptionMutation.Status.SUCCEEDED
    mutation.stripe_finished = True
    mutation.processed_at = timezone.now()
    mutation.save(
        update_fields=["status", "stripe_finished", "processed_at"]
    )


def _reconcile_locked(platform_sub_id):
    _stripe()
    platform_sub = (
        PlatformSubscription.objects
        .select_for_update()
        .get(id=platform_sub_id)
    )
    for mutation in _open_mutations(platform_sub):
        platform_sub.refresh_from_db()
        mutation.platform_subscription = platform_sub
        try:
            with transaction.atomic():
                _apply_local(mutation)
            if mutation.status == ClubSubscriptionMutation.Status.FAILED:
                continue
            _apply_stripe(mutation)
        except _Wait:
            if mutation.type in (
                ClubSubscriptionMutation.MutationType.SYNC_MEMBERS,
                ClubSubscriptionMutation.MutationType.DELETE_CLUB,
            ):
                continue
            return
        except Exception:
            logger.exception(
                "[PLATFORM SUB] mutation failed id=%s type=%s",
                mutation.id,
                mutation.type,
            )
            raise
        mutation.refresh_from_db()
        if mutation.status == ClubSubscriptionMutation.Status.FAILED:
            continue
        _mark_succeeded(mutation)


def reconcile_platform_subscription(platform_sub_id):
    _stripe()
    try:
        with platform_subscription_lock(platform_sub_id):
            with transaction.atomic():
                _reconcile_locked(platform_sub_id)
    except PlatformBusy:
        logger.info(
            "[PLATFORM SUB] reconcile skipped, locked id=%s",
            platform_sub_id,
        )


def reconcile_open_platform_mutations():
    _stripe()
    subscription_ids = (
        ClubSubscriptionMutation.objects
        .filter(status__in=OPEN_STATUSES)
        .values_list("platform_subscription_id", flat=True)
        .distinct()
    )
    for platform_sub_id in subscription_ids:
        try:
            reconcile_platform_subscription(platform_sub_id)
        except Exception:
            logger.exception(
                "[PLATFORM SUB] reconcile failed id=%s",
                platform_sub_id,
            )


def _subscription_payload(platform_sub, club):
    club.refresh_from_db()
    return {
        "subscribed": True,
        "stripe_subscription_id": platform_sub.stripe_subscription_id,
        "subscription_cancel_at_period_end": club.subscription_cancel_at_period_end,
        "subscription_active": club.subscription_active,
        "success": True,
    }


def _quantities_for_clubs(clubs):
    member_count = billable_member_count(clubs)
    worker_count = billable_worker_count(clubs)
    quantities = {settings.STRIPE_BASE_PRICE_ID: 1}
    full_price_members = min(member_count, 100)
    reduced_members = max(member_count - 100, 0)
    if full_price_members:
        quantities[settings.STRIPE_MEMBER_PRICE_ID] = full_price_members
    if reduced_members:
        quantities[settings.STRIPE_MEMBER_PRICE_ID_REDUCED] = reduced_members
    if worker_count:
        quantities[worker_price_id()] = worker_count
    return quantities


def _line_items_from_quantities(quantities):
    return [
        {"price": price_id, "quantity": quantity}
        for price_id, quantity in quantities.items()
    ]


def _drop_unpaid_platform_checkout(user):
    """Clear a checkout that was saved before payment existed.

    An already paid session is finished instead of deleted. An open
    session is expired so that page can no longer be paid. A paid
    subscription is never touched. Nothing is written when there is
    no leftover row.
    """
    platform_sub = PlatformSubscription.objects.filter(user_id=user.id).first()
    if not platform_sub or platform_sub.stripe_subscription_id:
        return None
    open_mutations = list(
        ClubSubscriptionMutation.objects.filter(
            platform_subscription=platform_sub,
            status__in=OPEN_STATUSES,
        )
    )
    for mutation in open_mutations:
        session_id = (mutation.payload or {}).get("checkout_session_id")
        if not session_id:
            continue
        try:
            session = stripe.checkout.Session.retrieve(session_id)
        except Exception:
            logger.exception(
                "[PLATFORM SUB] leftover checkout retrieve failed session=%s",
                session_id,
            )
            continue
        if session.get("status") == "complete":
            _checkout_completed_locked(session)
            platform_sub.refresh_from_db()
            return platform_sub
        if session.get("status") == "open":
            try:
                stripe.checkout.Session.expire(session_id)
            except Exception:
                logger.exception(
                    "[PLATFORM SUB] leftover checkout expire failed session=%s",
                    session_id,
                )
    if open_mutations:
        ClubSubscriptionMutation.objects.filter(
            id__in=[mutation.id for mutation in open_mutations],
        ).update(
            status=ClubSubscriptionMutation.Status.FAILED,
            processed_at=timezone.now(),
        )
    PlatformClub.objects.filter(
        platform_subscription=platform_sub,
        awaiting_checkout=True,
    ).delete()
    platform_sub.refresh_from_db()
    if platform_sub.stripe_subscription_id:
        return platform_sub
    if not platform_sub.clubs.exists():
        platform_sub.delete()
    return None


def _stripe_subscription_for_user(user):
    """A Stripe subscription already started for this owner, if Checkout finished."""
    try:
        result = stripe.Subscription.search(
            query=f"metadata['user_id']:'{user.id}'",
            limit=10,
        )
    except Exception:
        logger.exception("[PLATFORM SUB] subscription search failed user=%s", user.id)
        return None
    open_statuses = {"active", "trialing", "past_due", "unpaid", "incomplete"}
    for stripe_sub in result.data:
        if stripe_sub.get("status") in open_statuses:
            return stripe_sub
    return None


def _start_first_club_checkout(club, user):
    """Open Checkout for an owner who is not subscribed yet.

    No local subscription, club link, or mutation is written. Those are
    created when checkout.session.completed confirms the payment.
    """
    existing = _stripe_subscription_for_user(user)
    if existing:
        if existing.get("status") == "incomplete":
            raise PlatformActionError(IN_PROGRESS)
        raise PlatformActionError("すでに契約済みです。")

    finished = _drop_unpaid_platform_checkout(user)
    if finished and finished.stripe_subscription_id:
        return _subscription_payload(finished, club)

    session_kwargs = {
        "mode": "subscription",
        "payment_method_types": ["card"],
        "line_items": _line_items_from_quantities(_quantities_for_clubs([club])),
        "metadata": {
            "type": "platform_first_checkout",
            "club_id": str(club.id),
            "user_id": str(user.id),
        },
        "subscription_data": {
            "metadata": {
                "type": "platform_first_checkout",
                "user_id": str(user.id),
                "club_id": str(club.id),
            }
        },
        "success_url": f"https://{club.subdomain}.kaibaru.jp/?payment=success",
        "cancel_url": f"https://{club.subdomain}.kaibaru.jp/?payment=cancel",
    }
    email = (getattr(user, "email", "") or "").strip()
    if email:
        session_kwargs["customer_email"] = email
    session = stripe.checkout.Session.create(**session_kwargs)
    return {"id": session.id}


def _subscription_has_ended(platform_sub):
    """A canceled platform subscription is finished. A new checkout replaces it."""
    return bool(platform_sub) and platform_sub.status == "canceled"


def start_club_subscription(club, user):
    if club.owner_id != user.id:
        raise PlatformActionError("許可なし")
    if timezone.localdate().day == 1:
        raise PlatformActionError(FIRST_OF_MONTH_BLOCKED)

    _stripe()
    platform_sub = ensure_platform_subscription(user)
    if (
        not platform_sub
        or not platform_sub.stripe_subscription_id
        or _subscription_has_ended(platform_sub)
    ):
        return _start_first_club_checkout(club, user)

    existing_link = PlatformClub.objects.filter(club=club).first()
    if existing_link and existing_link.platform_subscription_id != platform_sub.id:
        raise PlatformActionError("このクラブは別の契約に入っています。")

    if platform_sub.stripe_subscription_id and near_payment(platform_sub):
        raise PlatformActionError(PAYMENT_WINDOW_BLOCKED)

    if (
        existing_link
        and not existing_link.awaiting_checkout
        and not existing_link.pending_removal
        and platform_sub.stripe_subscription_id
    ):
        raise PlatformActionError("すでに契約済みです。")

    if existing_link and existing_link.pending_removal:
        raise PlatformActionError("解約予約中です。再開してください。")

    with platform_subscription_lock(platform_sub.id):
        same = _assert_can_start(
            platform_sub,
            ClubSubscriptionMutation.MutationType.ADD_CLUB,
            club,
        )
        if same and (same.payload or {}).get("checkout_session_id"):
            session = stripe.checkout.Session.retrieve(
                same.payload["checkout_session_id"]
            )
            if session.get("status") == "open":
                return {"id": session["id"]}
            if session.get("status") == "complete":
                _checkout_completed_locked(session)
                platform_sub.refresh_from_db()
                return _subscription_payload(platform_sub, club)
            _fail_add_checkout(same)
            same = None
        if same and platform_sub.stripe_subscription_id:
            _run_inside_lock(platform_sub)
            platform_sub.refresh_from_db()
            return _subscription_payload(platform_sub, club)

        mutation = same or _create_mutation(
            platform_sub,
            ClubSubscriptionMutation.MutationType.ADD_CLUB,
            club,
        )
        with transaction.atomic():
            _apply_local(mutation)

        _apply_stripe(mutation)
        _mark_succeeded(mutation)
        platform_sub.refresh_from_db()
        return _subscription_payload(platform_sub, club)


def _run_inside_lock(platform_sub):
    with transaction.atomic():
        _reconcile_locked(platform_sub.id)


def unsubscribe_club(club, user):
    if club.owner_id != user.id:
        raise PlatformActionError("許可なし")
    link = PlatformClub.objects.filter(club=club).select_related(
        "platform_subscription"
    ).first()
    if not link or link.awaiting_checkout or not link.platform_subscription.stripe_subscription_id:
        raise PlatformActionError("契約がありません。")
    if link.pending_removal:
        raise PlatformActionError("すでに解約予約済みです。")

    platform_sub = link.platform_subscription
    if near_payment(platform_sub):
        raise PlatformActionError(PAYMENT_WINDOW_BLOCKED)

    covered = _covered_clubs(platform_sub)
    mutation_type = (
        ClubSubscriptionMutation.MutationType.CANCEL_SUBSCRIPTION
        if len(covered) <= 1
        else ClubSubscriptionMutation.MutationType.REMOVE_CLUB
    )

    with platform_subscription_lock(platform_sub.id):
        same = _assert_can_start(platform_sub, mutation_type, club)
        mutation = same or _create_mutation(platform_sub, mutation_type, club)
        with transaction.atomic():
            _apply_local(mutation)
        _apply_stripe(mutation)
        _mark_succeeded(mutation)

    return {"success": True, "subscription_cancel_at_period_end": True}


def resume_club_subscription(club, user):
    if club.owner_id != user.id:
        raise PlatformActionError("許可なし")
    link = PlatformClub.objects.filter(club=club).select_related(
        "platform_subscription"
    ).first()
    if not link or not link.pending_removal:
        raise PlatformActionError("解約予約がありません。")

    platform_sub = link.platform_subscription
    if near_payment(platform_sub):
        raise PlatformActionError(PAYMENT_WINDOW_BLOCKED)

    if link.removal_kind == REMOVAL_SUBSCRIPTION:
        mutation_type = ClubSubscriptionMutation.MutationType.RESUME_SUBSCRIPTION
    else:
        mutation_type = ClubSubscriptionMutation.MutationType.RESUME_CLUB

    with platform_subscription_lock(platform_sub.id):
        same = _assert_can_start(platform_sub, mutation_type, club)
        mutation = same or _create_mutation(platform_sub, mutation_type, club)
        with transaction.atomic():
            _apply_local(mutation)
        _apply_stripe(mutation)
        _mark_succeeded(mutation)

    return {"success": True, "subscription_cancel_at_period_end": False}


MEMBER_QUANTITY_TYPES = (
    ClubSubscriptionMutation.MutationType.MEMBER_QUANTITY,
    ClubSubscriptionMutation.MutationType.SYNC_MEMBERS,
)
WORKER_QUANTITY_TYPES = (
    ClubSubscriptionMutation.MutationType.WORKER_QUANTITY,
    ClubSubscriptionMutation.MutationType.SYNC_WORKERS,
)
DOMAIN_QUANTITY_TYPES = (
    ClubSubscriptionMutation.MutationType.SYNC_DOMAIN,
)


def _open_quantity_mutation(platform_sub_id, types):
    return ClubSubscriptionMutation.objects.filter(
        platform_subscription_id=platform_sub_id,
        type__in=types,
        status__in=OPEN_STATUSES,
    ).exists()


def _queue_quantity_sync(platform_sub, club, mutation_type, types, delay):
    with transaction.atomic():
        locked = (
            PlatformSubscription.objects
            .select_for_update()
            .get(id=platform_sub.id)
        )
        if not _open_quantity_mutation(locked.id, types):
            ClubSubscriptionMutation.objects.create(
                platform_subscription=locked,
                club=club,
                type=mutation_type,
                status=ClubSubscriptionMutation.Status.PENDING,
                payload={},
            )
    try:
        reconcile_platform_subscription(platform_sub.id)
    except Exception:
        logger.exception(
            "[PLATFORM SUB] quantity sync failed subscription=%s type=%s",
            platform_sub.id,
            mutation_type,
        )
    if _open_quantity_mutation(platform_sub.id, types):
        delay()


def queue_domain_sync(club):
    platform_sub = (
        PlatformSubscription.objects
        .filter(user_id=club.owner_id)
        .exclude(stripe_subscription_id__isnull=True)
        .exclude(stripe_subscription_id="")
        .first()
    )
    if not platform_sub:
        return

    def delay():
        from .tasks import reconcile_domain_fee_mutations
        reconcile_domain_fee_mutations.delay()

    _queue_quantity_sync(
        platform_sub,
        club,
        ClubSubscriptionMutation.MutationType.SYNC_DOMAIN,
        DOMAIN_QUANTITY_TYPES,
        delay,
    )


def queue_member_sync(club):
    link = (
        PlatformClub.objects
        .filter(club=club, awaiting_checkout=False)
        .select_related("platform_subscription")
        .first()
    )
    if not link or not link.platform_subscription.stripe_subscription_id:
        return

    def delay():
        from .tasks import reconcile_member_quantity_mutations
        reconcile_member_quantity_mutations.delay()

    _queue_quantity_sync(
        link.platform_subscription,
        club,
        ClubSubscriptionMutation.MutationType.MEMBER_QUANTITY,
        MEMBER_QUANTITY_TYPES,
        delay,
    )


def queue_worker_sync(club):
    link = (
        PlatformClub.objects
        .filter(club=club, awaiting_checkout=False)
        .select_related("platform_subscription")
        .first()
    )
    if not link or not link.platform_subscription.stripe_subscription_id:
        return

    def delay():
        from .tasks import reconcile_worker_quantity_mutations
        reconcile_worker_quantity_mutations.delay()

    _queue_quantity_sync(
        link.platform_subscription,
        club,
        ClubSubscriptionMutation.MutationType.WORKER_QUANTITY,
        WORKER_QUANTITY_TYPES,
        delay,
    )


def reconcile_open_mutations_of_type(types):
    _stripe()
    subscription_ids = (
        ClubSubscriptionMutation.objects
        .filter(status__in=OPEN_STATUSES, type__in=types)
        .values_list("platform_subscription_id", flat=True)
        .distinct()
    )
    for platform_sub_id in subscription_ids:
        try:
            reconcile_platform_subscription(platform_sub_id)
        except Exception:
            logger.exception(
                "[PLATFORM SUB] typed reconcile failed id=%s",
                platform_sub_id,
            )


def _platform_sub_for_user(user_id):
    platform_sub = PlatformSubscription.objects.filter(user_id=user_id).first()
    if platform_sub:
        return platform_sub
    try:
        return PlatformSubscription.objects.create(user_id=user_id)
    except Exception:
        platform_sub = PlatformSubscription.objects.filter(user_id=user_id).first()
        if platform_sub:
            return platform_sub
        raise


def _handle_first_checkout_completed(session):
    """Create the platform subscription only after the first payment."""
    metadata = session.get("metadata") or {}
    user_id = metadata.get("user_id")
    club_id = metadata.get("club_id")
    subscription_id = session.get("subscription")
    if not user_id or not club_id or not subscription_id:
        logger.error(
            "[PLATFORM SUB] first checkout missing ids session=%s",
            session.get("id"),
        )
        return True

    club = Club.all_objects.filter(id=club_id, is_deleted=False).first()
    if not club or str(club.owner_id) != str(user_id):
        logger.error(
            "[PLATFORM SUB] first checkout club mismatch session=%s club=%s user=%s",
            session.get("id"),
            club_id,
            user_id,
        )
        return True

    _stripe()
    platform_sub = _platform_sub_for_user(user_id)
    with platform_subscription_lock(platform_sub.id):
        platform_sub.refresh_from_db()
        if (
            platform_sub.stripe_subscription_id
            and platform_sub.stripe_subscription_id != subscription_id
            and not _subscription_has_ended(platform_sub)
        ):
            logger.error(
                "[PLATFORM SUB] first checkout duplicate local=%s stripe=%s",
                platform_sub.stripe_subscription_id,
                subscription_id,
            )
            try:
                stripe.Subscription.delete(subscription_id)
            except Exception:
                logger.exception(
                    "[PLATFORM SUB] failed to cancel duplicate %s",
                    subscription_id,
                )
            return True
        _checkout_completed_locked({
            "id": session.get("id"),
            "subscription": subscription_id,
            "customer": session.get("customer"),
            "invoice": session.get("invoice") or "",
            "metadata": {
                "type": "platform_first_checkout",
                "club_id": str(club_id),
                "user_id": str(user_id),
                "platform_subscription_id": str(platform_sub.id),
            },
        })
        with transaction.atomic():
            _reconcile_locked(platform_sub.id)
    return True


def handle_checkout_completed(session):
    metadata = session.get("metadata") or {}
    if metadata.get("type") == "platform_first_checkout":
        return _handle_first_checkout_completed(session)
    platform_sub_id = metadata.get("platform_subscription_id")
    if not platform_sub_id:
        return False
    _stripe()
    with platform_subscription_lock(int(platform_sub_id)):
        _checkout_completed_locked(session)
        with transaction.atomic():
            _reconcile_locked(int(platform_sub_id))
    return True


def _checkout_completed_locked(session):
    metadata = session.get("metadata") or {}
    platform_sub_id = metadata.get("platform_subscription_id")
    if not platform_sub_id:
        return
    platform_sub = PlatformSubscription.objects.filter(id=platform_sub_id).first()
    if not platform_sub:
        logger.error(
            "[PLATFORM SUB] checkout for missing subscription id=%s",
            platform_sub_id,
        )
        return

    subscription_id = session.get("subscription")
    customer_id = session.get("customer")
    replacing_ended = (
        subscription_id
        and platform_sub.stripe_subscription_id not in (None, "", subscription_id)
        and _subscription_has_ended(platform_sub)
    )
    if (
        subscription_id
        and platform_sub.stripe_subscription_id not in (None, "", subscription_id)
        and not replacing_ended
    ):
        logger.error(
            "[PLATFORM SUB] checkout subscription mismatch local=%s stripe=%s",
            platform_sub.stripe_subscription_id,
            subscription_id,
        )
        return
    if subscription_id:
        platform_sub.stripe_subscription_id = subscription_id
    if customer_id:
        platform_sub.stripe_customer_id = customer_id
    platform_sub.save(
        update_fields=[
            "stripe_subscription_id",
            "stripe_customer_id",
            "updated_at",
        ]
    )
    if platform_sub.stripe_subscription_id:
        stripe_sub = stripe.Subscription.retrieve(platform_sub.stripe_subscription_id)
        _remember_period(platform_sub, stripe_sub)

    club = None
    club_id = metadata.get("club_id")
    if club_id:
        club = Club.all_objects.filter(id=club_id, is_deleted=False).first()
    if club:
        link, _created = PlatformClub.objects.get_or_create(
            club=club,
            defaults={"platform_subscription": platform_sub},
        )
        was_awaiting = bool(link.awaiting_checkout) or _created
        link.awaiting_checkout = False
        link.pending_removal = False
        link.removal_kind = ""
        link.access_until = platform_sub.current_period_end
        link.save(
            update_fields=[
                "awaiting_checkout",
                "pending_removal",
                "removal_kind",
                "access_until",
            ]
        )
        _mirror_club(club, platform_sub, canceling=False)
        mirror_connected_account(platform_sub, clubs=[club])
        # First Checkout only. Replays (already activated) skip the mail.
        if was_awaiting:
            invoice_id = session.get("invoice") or ""
            send_subscription_activated_emails.delay(club.id, invoice_id)

    mutation_id = metadata.get("mutation_id")
    if mutation_id:
        ClubSubscriptionMutation.objects.filter(
            id=mutation_id,
            status__in=OPEN_STATUSES,
        ).update(
            status=ClubSubscriptionMutation.Status.SUCCEEDED,
            stripe_finished=True,
            local_state_applied=True,
            processed_at=timezone.now(),
        )


def _notify_extra_club_added(platform_sub, club_id):
    """Email when an extra club is quantity-added (not first Checkout)."""
    if not club_id:
        return
    platform_sub.refresh_from_db()
    prorations = platform_prorations(platform_sub)
    prorated_yen = int(prorations.get("prorated_clubs_yen") or 0)
    if prorated_yen <= 0:
        prorated_yen = int(prorations.get("prorated_yen") or 0)
    send_platform_club_added_email.delay(club_id, prorated_yen)


def handle_invoice_paid(invoice):
    subscription_id = _invoice_subscription_id(invoice)
    if not subscription_id:
        return False
    platform_sub = PlatformSubscription.objects.filter(
        stripe_subscription_id=subscription_id
    ).first()
    if not platform_sub:
        return False
    _stripe()
    with platform_subscription_lock(platform_sub.id):
        _invoice_paid_locked(platform_sub, invoice)
        with transaction.atomic():
            _reconcile_locked(platform_sub.id)
    return True


def _invoice_paid_locked(platform_sub, invoice):
    if platform_sub.last_paid_invoice_id == invoice["id"]:
        return
    stripe_sub = stripe.Subscription.retrieve(platform_sub.stripe_subscription_id)
    _remember_period(platform_sub, stripe_sub)
    platform_sub.last_paid_invoice_id = invoice["id"]
    platform_sub.save(update_fields=["last_paid_invoice_id", "updated_at"])
    if invoice.get("billing_reason") in (
        "subscription_cycle",
        "subscription_create",
        "subscription_update",
    ):
        clear_platform_prorations(platform_sub)

    if invoice.get("billing_reason") == "subscription_cycle":
        _delete_clubs_on_renewal(platform_sub)

    for link, club in _links(platform_sub):
        if link.awaiting_checkout or club.is_deleted:
            continue
        canceling = link.pending_removal or platform_sub.cancel_at_period_end
        _mirror_club(club, platform_sub, canceling=canceling)
        club.last_paid_invoice_id = invoice["id"]
        club.save(update_fields=["last_paid_invoice_id"])
    # Initial activate mail is sent from checkout.session.completed.
    # Extra-club / domain mails are sent from those mutation paths.
    # Renewals only use the cycle receipt here.
    if invoice.get("billing_reason") == "subscription_cycle":
        send_platform_cycle_paid_email.delay(platform_sub.id, invoice["id"])


def _delete_clubs_on_renewal(platform_sub):
    today = timezone.localdate()
    for link, club in _links(platform_sub):
        if link.removal_kind != REMOVAL_CLUB or club.is_deleted:
            continue
        club.subscription_active = False
        club.is_deleted = True
        club.deleted_at = today
        club.save(
            update_fields=["subscription_active", "is_deleted", "deleted_at"]
        )
        _queue_deleted_club_cleanup(club)


def handle_subscription_deleted(stripe_sub):
    platform_sub = PlatformSubscription.objects.filter(
        stripe_subscription_id=stripe_sub["id"]
    ).first()
    if not platform_sub:
        return False
    _stripe()
    with platform_subscription_lock(platform_sub.id):
        _end_platform_subscription(platform_sub)
    return True


def _end_platform_subscription(platform_sub):
    today = timezone.localdate()
    for _link, club in _links(platform_sub):
        if club.is_deleted:
            continue
        club.subscription_active = False
        club.subscription_cancel_at_period_end = False
        club.is_deleted = True
        club.deleted_at = today
        club.save(
            update_fields=[
                "subscription_active",
                "subscription_cancel_at_period_end",
                "is_deleted",
                "deleted_at",
            ]
        )
        _queue_deleted_club_cleanup(club)
    platform_sub.status = "canceled"
    platform_sub.cancel_at_period_end = False
    platform_sub.save(
        update_fields=["status", "cancel_at_period_end", "updated_at"]
    )


def _force_end_platform_subscription(platform_sub):
    try:
        with platform_subscription_lock(platform_sub.id):
            try:
                stripe.Subscription.delete(platform_sub.stripe_subscription_id)
            except stripe.error.InvalidRequestError:
                logger.info(
                    "[PLATFORM SUB] scheduled subscription already gone id=%s",
                    platform_sub.id,
                )
            _end_platform_subscription(platform_sub)
    except PlatformBusy:
        logger.info(
            "[PLATFORM SUB] skip finish, locked id=%s",
            platform_sub.id,
        )
    except Exception:
        logger.exception(
            "[PLATFORM SUB] failed to finish scheduled subscription id=%s",
            platform_sub.id,
        )


def delete_overdue_platform_subscriptions(today):
    """Cancel platform subscriptions that are still unpaid 28 days after period end.

    One the owner already scheduled to end is closed if Stripe has not
    ended it by the day after the period.
    """
    _stripe()
    for platform_sub in PlatformSubscription.objects.exclude(
        stripe_subscription_id__isnull=True
    ).exclude(stripe_subscription_id=""):
        if platform_sub.status == "canceled" or not platform_sub.current_period_end:
            continue
        period_end = timezone.localtime(platform_sub.current_period_end).date()
        days_past = (today - period_end).days
        if platform_sub.cancel_at_period_end:
            if days_past < 1:
                continue
            _force_end_platform_subscription(platform_sub)
            continue
        if days_past < 28:
            continue
        clubs = [
            club
            for _link, club in _links(platform_sub)
            if not club.is_deleted
        ]
        try:
            with platform_subscription_lock(platform_sub.id):
                try:
                    stripe.Subscription.delete(platform_sub.stripe_subscription_id)
                except stripe.error.InvalidRequestError:
                    logger.info(
                        "[PLATFORM SUB] overdue subscription already gone id=%s",
                        platform_sub.id,
                    )
                _end_platform_subscription(platform_sub)
        except PlatformBusy:
            logger.info(
                "[PLATFORM SUB] skip overdue delete, locked id=%s",
                platform_sub.id,
            )
            continue
        except Exception:
            logger.exception(
                "[PLATFORM SUB] failed to delete overdue id=%s",
                platform_sub.id,
            )
            continue
        for club in clubs:
            owner = club.owner
            send_club_deleted_emails.delay({
                "subdomain": club.subdomain,
                "owner_name": owner.get_full_name() if owner else "",
                "owner_email": owner.email if owner else settings.SERVER_EMAIL,
                "language": getattr(club, "language", "ja"),
                "reason": (
                    "We did not receive payment, and the grace period has ended."
                    if getattr(club, "language", "ja") == "en"
                    else "お支払いが確認できず、一定期間が経過したため"
                ),
            })
